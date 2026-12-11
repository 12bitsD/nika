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
    CONSULT_FORBIDDEN_TOOLS as CONSULT_FORBIDDEN_TOOLS,
)
from .contracts import (
    ApprovalScope,
    ExecutionMode,
    ReportStatus,
    SessionIdentity,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from .db import ChildTaskSpec, NikaLedger, TaskRecord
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
    ident: SessionIdentity | None,
    args: Mapping[str, Any],
    *,
    allow_main_need_decision: bool = False,
) -> tuple[SessionIdentity, ReportStatus, str]:
    """Validate report_task role, non-empty summary, and consult-done rule."""
    if ident is None:
        raise ValueError("Unbound session identity")
    if ident.specialist == SpecialistId.MAIN and not (
        allow_main_need_decision
        and str(args.get("status")) == ReportStatus.NEED_DECISION.value
    ):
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
        raw_ident = self.runtime.get_identity(ctx.session_id)
        plan_bash_req = (
            self.runtime.latest_plan_bash_request(
                ctx.session_id, raw_ident.thread_key
            )
            if raw_ident is not None
            and raw_ident.thread_key
            and self.runtime.session_execution_mode(ctx.session_id)
            == ExecutionMode.PLAN.value
            else None
        )
        ident, rep, summary = _require_report_args(
            raw_ident,
            args,
            allow_main_need_decision=plan_bash_req is not None,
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
        scope = (
            ApprovalScope.PLAN_BASH.value
            if rep == ReportStatus.NEED_DECISION and plan_bash_req is not None
            else None
        )
        if scope == ApprovalScope.PLAN_BASH.value and plan_bash_req is not None:
            self.runtime.bind_plan_bash_task(task.task_id, plan_bash_req)
            self.runtime.clear_plan_bash_requests(ctx.session_id)
        await self.ledger.record_report(
            task.task_id,
            rep,
            summary,
            approval_scope=scope,
            handoff_target=handoff_target,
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


def register_specialist_orchestration(
    runtime: NikaToolRuntime,
    ledger: NikaLedger,
    packs: Mapping[SpecialistId, SpecialistPack] | Mapping[str, SpecialistPack],
    run_consult: Callable[[TaskRecord], Awaitable[str | None]],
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
        runtime.register(
            CONSULT_PEER_SPEC,
            handlers.consult,
            roles=["main", "coder", "doc_research"],
        )
