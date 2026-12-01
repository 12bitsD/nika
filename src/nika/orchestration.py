"""Specialist orchestration tools: report_task and consult_peer.

Spec / Ownership:
- report_task: lets non-main specialists conclude a turn with status
  done / need_decision / blocked / handoff (capped at 1 handoff per event;
  consult children may only report done).
- consult_peer: lets allowed depth=0 callers trigger a read-only, isolated,
  idempotent blind peer review (depth=1 cap, no self-consult). The name denylist
  is backed by refined ToolEffect guards for native, dynamic, and MCP runtimes;
  lifecycle tools retain their own depth/status invariants.
- Invariant failures raise ValueError and flow through ToolRegistry.execute.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

from .contracts import (
    ReportStatus,
    SessionIdentity,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from .db import NikaLedger
from .ledger_records import ChildTaskSpec, TaskRecord
from .packs import SpecialistPack
from .tools import NikaToolRuntime

REPORT_STATUSES = (
    ReportStatus.DONE,
    ReportStatus.NEED_DECISION,
    ReportStatus.BLOCKED,
    ReportStatus.HANDOFF,
)
REPORT_STATUS_VALUES = tuple(s.value for s in REPORT_STATUSES)
CONSULT_ALLOWED_CALLERS = (
    SpecialistId.MAIN,
    SpecialistId.CODER,
    SpecialistId.DOC_RESEARCH,
)
CONSULT_TARGETS = (
    SpecialistId.TOP_TALENT,
    SpecialistId.CODER,
    SpecialistId.DOC_RESEARCH,
    SpecialistId.EVAL,
)
CONSULT_FORBIDDEN_TOOLS = (
    "write",
    "edit",
    "bash",
    "git_host_push",
    "pocket",
    "lark_full",
    "wiki_propose_or_write",
    "schedule_ctl",
    "session_ctl",
    "dispatch_task",
    "device_link",
    "device_transfer",
)

REPORT_TASK_SPEC = ToolSpec(
    name="report_task",
    description=(
        "Conclude a specialist task ('done', 'need_decision' to pause for "
        "user approval, 'blocked', or 'handoff' to return out-of-scope "
        "requests to main) with a concise summary."
    ),
    parameters={
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": list(REPORT_STATUS_VALUES)},
            "summary": {"type": "string", "minLength": 1},
        },
        "required": ["status", "summary"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)

CONSULT_PEER_SPEC = ToolSpec(
    name="consult_peer",
    description=(
        "Request a read-only clean-context blind review from a peer "
        "specialist (depth=1 cap). Pass ONLY the artifact and question; "
        "never include chat history, secrets, or leading bias."
    ),
    parameters={
        "type": "object",
        "properties": {
            "specialist": {
                "type": "string",
                "enum": [t.value for t in CONSULT_TARGETS],
            },
            "artifact": {"type": "string", "minLength": 1},
            "question": {"type": "string", "minLength": 1},
        },
        "required": ["specialist", "artifact", "question"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.PARALLEL,
    effect=ToolEffect.IDEMPOTENT,
)


def _require_report_args(
    ident: SessionIdentity | None, args: Mapping[str, Any]
) -> tuple[SessionIdentity, ReportStatus, str]:
    """Validate report_task role, non-empty summary, and consult-done rule."""
    if ident is None or ident.specialist == SpecialistId.MAIN:
        raise ValueError("Only specialists may call report_task")
    summary = str(args["summary"]).strip()
    if not summary:
        raise ValueError("summary must be non-empty")
    rep = ReportStatus(str(args["status"]))
    if ident.kind == TaskKind.CONSULT and rep != ReportStatus.DONE:
        raise ValueError("consult_peer may only report status='done'")
    return ident, rep, summary


def _require_consult_args(
    ident: SessionIdentity | None,
    args: Mapping[str, Any],
    packs: Mapping[SpecialistId, SpecialistPack]
    | Mapping[str, SpecialistPack],
) -> tuple[SessionIdentity, SpecialistId, str]:
    """Validate depth=0 caller, non-empty artifact/question, and peer pack."""
    if ident is None:
        raise ValueError("Unbound session identity")
    if ident.depth >= 1 or ident.kind == TaskKind.CONSULT:
        raise ValueError("Nested consult_peer is forbidden at depth >= 1")
    if ident.specialist not in CONSULT_ALLOWED_CALLERS:
        raise ValueError(f"{ident.specialist} may not call consult_peer")
    artifact = str(args["artifact"]).strip()
    question = str(args["question"]).strip()
    if not artifact or not question:
        raise ValueError("artifact and question must be non-empty")
    target = SpecialistId(str(args["specialist"]))
    if target not in packs and target.value not in packs:
        raise ValueError(f"Peer specialist '{target.value}' unavailable")
    if target == ident.specialist:
        raise ValueError(f"{ident.specialist} may not consult itself")
    prompt = (
        f"[Peer Review Question]\n{question}\n\n"
        f"[Artifact Under Review]\n{artifact}"
    )
    return ident, target, prompt


async def _execute_or_replay_consult(
    ledger: NikaLedger,
    child: TaskRecord,
    run_consult: Callable[[TaskRecord], Awaitable[str | None]],
) -> Completed:
    """Execute consult child once per (parent, call_key); replay cached DONE."""
    if child.status == TaskStatus.DONE:
        return Completed(child.summary or "(empty review)")
    if child.status == TaskStatus.RUNNING:
        raise RuntimeError("Concurrent duplicate consult_peer rejected")
    if child.status == TaskStatus.FAILED:
        await ledger.set_task_status(child.task_id, TaskStatus.QUEUED)
    out = await run_consult(child)
    if not out:
        raise RuntimeError("consult_peer failed or produced no output")
    return Completed(out)


@dataclass(frozen=True)
class _OrchestrationHandlers:
    """Bound handlers for report_task and consult_peer."""

    runtime: NikaToolRuntime
    ledger: NikaLedger
    packs: Mapping[SpecialistId, SpecialistPack] | Mapping[str, SpecialistPack]
    run_consult: Callable[[TaskRecord], Awaitable[str | None]]

    async def report(
        self, args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        ident, rep, summary = _require_report_args(
            self.runtime.get_identity(ctx.session_id), args
        )
        task = await self.ledger.get_task(ident.task_id)
        if task is None:
            raise LookupError("Task not found")
        if rep == ReportStatus.HANDOFF:
            ev_key = task.origin_event_id or task.task_id
            if await self.ledger.count_handoffs(ev_key) >= 1:
                raise ValueError(
                    "Handoff limit (1) reached; report blocked instead"
                )
        await self.ledger.record_report(task.task_id, rep, summary)
        return Completed(summary, concludes_turn=True)

    async def consult(
        self, args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        ident, target, prompt = _require_consult_args(
            self.runtime.get_identity(ctx.session_id), args, self.packs
        )
        parent = await self.ledger.get_task(ident.task_id)
        if parent is None:
            raise LookupError("Parent task missing")
        call_key = ctx.operation_id or f"consult_{ctx.turn}_{ctx.step}"
        child = await self.ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=parent.task_id,
                origin_event_id=parent.origin_event_id or parent.task_id,
                origin_call_id=call_key,
                thread_key=parent.thread_key,
                kind=TaskKind.CONSULT,
                specialist=target,
                depth=1,
                prompt=prompt,
                reply_target=None,
            )
        )
        return await _execute_or_replay_consult(
            self.ledger, child, self.run_consult
        )


def register_specialist_orchestration(
    runtime: NikaToolRuntime,
    ledger: NikaLedger,
    packs: Mapping[SpecialistId, SpecialistPack]
    | Mapping[str, SpecialistPack],
    run_consult: Callable[[TaskRecord], Awaitable[str | None]],
) -> None:
    """Register report_task and consult_peer once onto the shared runtime."""
    existing = {spec.name for spec in runtime.catalog()}
    handlers = _OrchestrationHandlers(runtime, ledger, packs, run_consult)
    if "report_task" not in existing:
        runtime.register(REPORT_TASK_SPEC, handlers.report)
    if "consult_peer" not in existing:
        runtime.register(CONSULT_PEER_SPEC, handlers.consult)
