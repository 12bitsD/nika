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

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

from nika.contracts import (
    CONSULT_FORBIDDEN_TOOLS as CONSULT_FORBIDDEN_TOOLS,
)
from nika.contracts import (
    ReportStatus,
    SessionIdentity,
    SpecialistId,
    TaskKind,
    TaskStatus,
    parse_specialist,
)
from nika.core.tools import NikaToolRuntime
from nika.skills.packs import SpecialistPack, is_hidden_specialist
from nika.storage.db import ChildTaskSpec, NikaLedger, TaskRecord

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
REPORT_TASK_SPEC = ToolSpec(
    name="report_task",
    description="回复发起方：交回协作/盲审结果、请求拍板或转交对话",
    parameters={
        "type": "object",
        "properties": {
            "status": {
                "type": "string",
                "enum": list(REPORT_STATUS_VALUES),
                "description": (
                    "done 完成，need_decision 待拍板，blocked 受阻，"
                    "handoff 交回 main"
                ),
            },
            "summary": {"type": "string", "minLength": 1},
            "target": {
                "type": "string",
                "minLength": 1,
                "description": (
                    "Target specialist when status='handoff' (default 'main')"
                ),
            },
        },
        "required": ["status", "summary"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)

CONSULT_PEER_SPEC = ToolSpec(
    name="consult_peer",
    description="请其他角色对指定材料进行无上下文盲审",
    parameters={
        "type": "object",
        "properties": {
            "specialist": {
                "type": "string",
                "enum": [t.value for t in CONSULT_TARGETS],
            },
            "artifact": {
                "type": "string",
                "minLength": 1,
                "description": "待审材料（不含对话历史、密钥或倾向性暗示）",
            },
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
    if ident is None:
        raise ValueError("Unbound session identity")
    if ident.specialist == SpecialistId.MAIN:
        target = str(args.get("target") or "").strip()
        if str(args.get("status")) != ReportStatus.HANDOFF.value or target in (
            "",
            SpecialistId.MAIN.value,
        ):
            raise ValueError(
                "main may only call report_task for explicit handoff target"
            )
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
    packs: Mapping[SpecialistId, SpecialistPack] | Mapping[str, SpecialistPack],
) -> tuple[SessionIdentity, SpecialistId | str, str]:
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
    target = parse_specialist(str(args["specialist"]).strip())
    if target not in packs and str(target) not in packs:
        raise ValueError(f"Peer specialist '{target}' unavailable")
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
    if child.stop_reason:
        raise RuntimeError("consult_peer task was cancelled")
    if child.status == TaskStatus.FAILED:
        if not await ledger.set_task_status(
            child.task_id, TaskStatus.QUEUED
        ):
            raise RuntimeError("consult_peer task was cancelled")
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
        handoff_target = ""
        if rep == ReportStatus.HANDOFF:
            ev_key = task.origin_event_id or task.task_id
            if await self.ledger.count_handoffs(ev_key) >= 1:
                raise ValueError(
                    "Handoff limit (1) reached; report blocked instead"
                )
            handoff_target = str(args.get("target") or "").strip()
            if handoff_target:
                if handoff_target == str(ident.specialist):
                    raise ValueError("Cannot hand off to self")
                if handoff_target not in {str(k) for k in self.packs}:
                    raise ValueError(
                        f"Handoff target '{handoff_target}' unavailable"
                    )
                if is_hidden_specialist(self.packs, handoff_target):
                    raise ValueError(
                        f"Handoff target '{handoff_target}' is hidden"
                    )
        recorded = await self.ledger.record_report(
            task.task_id, rep, summary, handoff_target=handoff_target
        )
        if not recorded:
            raise RuntimeError(
                "Task was stopped or settled; ignoring late report_task"
            )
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


def with_specialist_enum(spec: ToolSpec, names: Sequence[str]) -> ToolSpec:
    """Return a copy of spec with properties.specialist.enum set to names."""
    params = dict(spec.parameters)
    props = dict(params["properties"])
    props["specialist"] = {**props["specialist"], "enum": list(names)}
    params["properties"] = props
    return replace(spec, parameters=params)


def register_specialist_orchestration(
    runtime: NikaToolRuntime,
    ledger: NikaLedger,
    packs: Mapping[SpecialistId, SpecialistPack] | Mapping[str, SpecialistPack],
    run_consult: Callable[[TaskRecord], Awaitable[str | None]],
    *,
    specialists: Sequence[str] | None = None,
) -> None:
    """Register report_task and consult_peer once onto the shared runtime."""
    existing = {spec.name for spec in runtime.catalog()}
    handlers = _OrchestrationHandlers(runtime, ledger, packs, run_consult)
    if "report_task" not in existing:
        runtime.register(
            REPORT_TASK_SPEC,
            handlers.report,
            roles=["main", "coder", "doc_research", "eval", "top_talent"],
        )
    if "consult_peer" not in existing:
        names = (
            list(specialists)
            if specialists
            else [t.value for t in CONSULT_TARGETS]
        )
        runtime.register(
            with_specialist_enum(CONSULT_PEER_SPEC, names),
            handlers.consult,
            roles=["main", "coder", "doc_research"],
        )
