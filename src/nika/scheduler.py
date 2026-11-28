"""Task scheduler, delivery owner, dispatch_task tool, and crash recovery.

Spec / Ownership:
- Ingress chain: accept_ingress -> exhaustive match on IngressAction
  (DUPLICATE / STEER_ACTIVE / RESUME_DECISION / HOLD_BLOCKED / START_NEW).
- Execution chain: load pack -> hydrate prior surface messages -> scope tools
  & skills -> run nextloop.AgentLoop -> settle delivery -> spawn handoff.
- Recovery chain: online/offline share _recover(*, resume_queued) so RUNNING
  redelivery and QUEUED handling stay symmetric.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, assert_never

from nextloop import (
    AgentLoop,
    Completed,
    CompositeToolRuntime,
    EventStore,
    FinalMessage,
    LoopConfig,
    Message,
    ModelProvider,
    ToolConfig,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolRegistry,
    ToolRuntime,
    ToolSpec,
    TurnContext,
    TurnOutcome,
    TurnStatus,
    skill_view,
)
from nextloop.execute.result_read import with_result_reads

from .contracts import (
    ControlAction,
    ControlActionKind,
    IngressEnvelope,
    OutputEventKind,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    SessionIdentity,
    SpecialistId,
    TaskKind,
    TaskStatus,
    verify_nextloop_version,
)
from .db import (
    APPROVAL_SCOPES,
    ChildTaskSpec,
    IngressAction,
    NikaLedger,
    TaskRecord,
)
from .events import OutputEventBus, UnifiedPreviewBridge
from .feishu import (
    ActionCardTransport,
    FeishuTransport,
    LiveStatusCardSession,
    PreviewProgressBridge,
)
from .memory_prefix import (
    FrozenPrefixAssembler,
    SoftAwareness,
    format_soft_awareness,
)
from .orchestration import (
    CONSULT_FORBIDDEN_TOOLS,
    register_specialist_orchestration,
)
from .packs import SpecialistPack
from .pocket import PocketCallbackNotice
from .sessions import iter_surface_messages
from .tools import NikaToolRuntime, OutermostToolRuntime

ORCHESTRATION_TOOLS = ("dispatch_task", "report_task", "consult_peer")
_COMPLETED_PREFIX_LIMIT = 256

SKILL_VIEW_SPEC = ToolSpec(
    name="skill_view",
    description="Load instructions for an available Skill",
    parameters={
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "required": ["name"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.PARALLEL,
    effect=ToolEffect.READ_ONLY,
)

DISPATCH_TOOL_SPEC = ToolSpec(
    name="dispatch_task",
    description=(
        "Dispatch a heavy multi-step task to a specialist "
        "('coder', 'doc_research', 'eval', 'top_talent') with "
        "complete goal and constraints."
    ),
    parameters={
        "type": "object",
        "properties": {
            "specialist": {
                "type": "string",
                "enum": ["coder", "doc_research", "eval", "top_talent"],
            },
            "goal": {"type": "string", "minLength": 1},
        },
        "required": ["specialist", "goal"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)

logger = logging.getLogger(__name__)


@dataclass
class SchedulerDeps:
    """Injected runtime dependencies for NikaScheduler."""

    ledger: NikaLedger
    store: EventStore
    provider: ModelProvider
    runtime: NikaToolRuntime
    packs: Mapping[Any, SpecialistPack]
    feishu_transport: FeishuTransport
    shared_skills_dir: Path | None = None
    pocket_callback_sender: Callable[[PocketCallbackNotice], Any] | None = None
    event_bus: OutputEventBus | None = None
    memory_dir: Path | None = None
    red_lines: str = ""
    clock: Callable[[], float] = time.monotonic
    provider_resolver: Callable[[str], ModelProvider] | None = None
    on_feishu_card_created: Callable[[str, str], None] | None = None
    specialist_tools: Mapping[str, frozenset[str]] | None = None
    specialist_mcp_configs: Mapping[str, Sequence[ToolConfig]] | None = None


@dataclass(frozen=True)
class RecoverySummary:
    """Counts produced by online or offline startup recovery."""

    redelivered: int
    failed_interrupted: int
    resumed_queued: int


def _lookup_pack(
    packs: Mapping[Any, SpecialistPack],
    specialist: SpecialistId | str,
) -> SpecialistPack | None:
    by_str: Mapping[Any, SpecialistPack] = packs
    found = by_str.get(specialist)
    return found if found is not None else by_str.get(str(specialist))


def _append_missing_receipts(text: str, receipts: Sequence[str]) -> str:
    """Guarantee Wiki commit receipts appear in the delivered reply."""
    missing = [rec for rec in receipts if rec not in text]
    return "\n\n".join([text.rstrip(), *missing]) if missing else text


def _decision_validation_error(
    action: ControlAction, active: TaskRecord | None
) -> dict[str, Any] | None:
    if action.decision.lower() not in ("approve", "reject"):
        return {
            "ok": False,
            "action": "decide",
            "error": "invalid_decision",
        }
    if active is None or active.status != TaskStatus.NEED_DECISION:
        return {"ok": False, "action": "decide"}
    if action.approval_id not in ("", "default", active.task_id):
        return {
            "ok": False,
            "action": "decide",
            "error": "invalid_approval_id",
        }
    scope = active.pending_approval_scope
    if scope and scope not in APPROVAL_SCOPES:
        return {
            "ok": False,
            "action": "decide",
            "error": "invalid_approval_scope",
        }
    return None


class TaskDeliveryOwner:
    """Single-flight delivery sink bridging nextloop FinalMessage to channels."""

    def __init__(
        self,
        task: TaskRecord,
        deps: SchedulerDeps,
        bridge: PreviewProgressBridge | UnifiedPreviewBridge | None = None,
    ) -> None:
        self._task = task
        self._deps = deps
        self._bridge = bridge

    def _card_bridge(self) -> PreviewProgressBridge | None:
        if isinstance(self._bridge, UnifiedPreviewBridge):
            return self._bridge.card_bridge
        return self._bridge

    async def deliver(self, message: FinalMessage) -> None:
        """Flush progress card, append receipts, send externally, and settle DB."""
        if self._bridge is not None:
            await self._bridge.flush()
        latest = await self._deps.ledger.get_task(self._task.task_id)
        if latest is None:
            raise LookupError(f"Task missing on delivery: {self._task.task_id}")
        receipts = self._deps.runtime.get_wiki_receipts(latest.session_id)
        locked = self._deps.runtime.is_cloud_locked(latest.session_id)
        if locked:
            alert_reason = "cloud_locked"
        elif latest.report_status in (
            ReportStatus.NEED_DECISION,
            ReportStatus.BLOCKED,
        ):
            alert_reason = latest.report_status.value
        else:
            alert_reason = ""
        text = _append_missing_receipts(
            latest.summary or message.content, receipts
        )
        suppress_external = latest.kind == TaskKind.CONSULT or (
            latest.report_status
            in (ReportStatus.HANDOFF, ReportStatus.DISPATCHED)
        )
        if not suppress_external:
            await self._send_external(latest, text, alert_reason)
            if self._deps.event_bus is not None:
                ev_kind: OutputEventKind = (
                    "need_decision"
                    if latest.report_status == ReportStatus.NEED_DECISION
                    else "final"
                )
                payload: dict[str, Any] = {
                    "text": text,
                    "final_message_id": message.final_message_id,
                    "alert_reason": alert_reason,
                    "approval_id": latest.task_id,
                }
                await self._deps.event_bus.emit(
                    thread_key=latest.thread_key,
                    task_id=latest.task_id,
                    session_id=latest.session_id,
                    specialist=str(latest.specialist),
                    kind=ev_kind,
                    payload=payload,
                )
        await self._deps.ledger.settle_delivered(
            latest.task_id, message.final_message_id, text
        )
        thread = await self._deps.ledger.get_thread(latest.thread_key)
        source = getattr(
            thread, "source", latest.thread_key.split(":", 1)[0]
        )
        await self._deps.ledger.upsert_trace_fts(
            session_id=latest.session_id,
            thread_key=latest.thread_key,
            source=source,
            specialist=str(latest.specialist),
            content=f"USER: {latest.prompt}\nAGENT: {text}",
        )
        self._deps.runtime.pop_wiki_receipts(latest.session_id)
        self._deps.runtime.pop_cloud_locked(latest.session_id)

    async def notify_failure(self, error: str) -> None:
        """Emit and deliver a terminal failure without settling the task."""
        detail = error.strip() or "turn failed"
        text = f"ERROR: {detail}"
        if self._deps.event_bus is not None:
            try:
                await self._deps.event_bus.emit(
                    thread_key=self._task.thread_key,
                    task_id=self._task.task_id,
                    session_id=self._task.session_id,
                    specialist=str(self._task.specialist),
                    kind="error",
                    payload={"text": text, "error": detail},
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to emit task error event: %s", exc)
        if self._task.kind != TaskKind.CONSULT:
            await self._send_external(
                self._task, text, "failed", failure=True
            )

    async def _send_feishu_card(
        self,
        task: TaskRecord,
        target: ReplyTarget,
        text: str,
        *,
        failure: bool,
    ) -> None:
        state = "error" if failure else "final"
        approval_id = ""
        if not failure and task.report_status == ReportStatus.NEED_DECISION:
            state = "need_decision"
            approval_id = task.task_id
        card_bridge = self._card_bridge()
        if card_bridge is not None:
            await card_bridge.card.finalize(
                text, state=state, approval_id=approval_id
            )
        elif isinstance(self._deps.feishu_transport, ActionCardTransport):
            await self._deps.feishu_transport.send_action_card(
                target.channel_id,
                text,
                thread_key=task.thread_key,
                state=state,
                approval_id=approval_id,
            )
        else:
            await self._deps.feishu_transport.send_card(
                target.channel_id, text
            )

    async def _send_external(
        self,
        task: TaskRecord,
        text: str,
        alert_reason: str,
        *,
        failure: bool = False,
    ) -> None:
        target = task.reply_target
        if target is None:
            return
        if target.kind == ReplyKind.FEISHU_CARD:
            await self._send_feishu_card(task, target, text, failure=failure)
        elif target.kind == ReplyKind.FEISHU_COMMENT:
            cid = str(target.metadata.get("comment_id", "")).strip()
            if not cid:
                raise ValueError(
                    f"Missing comment_id on FEISHU_COMMENT task {task.task_id}"
                )
            await self._deps.feishu_transport.reply_comment(
                target.channel_id, cid, text
            )
        elif target.kind == ReplyKind.POCKET_CALLBACK:
            if self._deps.pocket_callback_sender is None:
                logger.warning(
                    "Skipping Pocket callback for %s: no sender configured",
                    task.task_id,
                )
                return
            await self._deps.pocket_callback_sender(
                PocketCallbackNotice(target, text, alert_reason)
            )


class NikaScheduler:
    """Async coordinator owning ingress routing, turn execution, and recovery."""

    def __init__(self, deps: SchedulerDeps) -> None:
        verify_nextloop_version()
        self._deps = deps
        self._loop = AgentLoop()
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._runners: dict[str, asyncio.Task[None]] = {}
        self._bridges: dict[
            str, PreviewProgressBridge | UnifiedPreviewBridge
        ] = {}
        self._pending_steers: dict[str, list[tuple[str, str]]] = {}
        self._prefixes = FrozenPrefixAssembler(deps.memory_dir)
        self._live_prefix_sessions: set[str] = set()
        self._completed_prefix_sessions: deque[str] = deque()
        self._register_orchestration_tools()

    def _release_prefix(self, session_id: str) -> None:
        self._prefixes.release(session_id)
        self._live_prefix_sessions.discard(session_id)
        if session_id in self._completed_prefix_sessions:
            self._completed_prefix_sessions = deque(
                sid
                for sid in self._completed_prefix_sessions
                if sid != session_id
            )

    def _complete_prefix(self, session_id: str) -> None:
        self._live_prefix_sessions.discard(session_id)
        if session_id in self._completed_prefix_sessions:
            return
        self._completed_prefix_sessions.append(session_id)
        if len(self._completed_prefix_sessions) > _COMPLETED_PREFIX_LIMIT:
            oldest = self._completed_prefix_sessions.popleft()
            self._release_prefix(oldest)

    def set_provider(self, provider: ModelProvider) -> None:
        """Swap the ModelProvider used by subsequent turns (tests/hot-swap)."""
        self._deps.provider = provider

    def set_provider_resolver(
        self, resolver: Callable[[str], ModelProvider] | None
    ) -> None:
        """Swap specialist-aware routing used by subsequent turns."""
        self._deps.provider_resolver = resolver

    def _register_orchestration_tools(self) -> None:
        existing = {spec.name for spec in self._deps.runtime.catalog()}
        if "dispatch_task" not in existing:
            self._deps.runtime.register(
                DISPATCH_TOOL_SPEC, self._handle_dispatch_tool
            )
        register_specialist_orchestration(
            self._deps.runtime,
            self._deps.ledger,
            self._deps.packs,
            self._run_consult_child,
        )

    async def _run_consult_child(self, child: TaskRecord) -> str | None:
        """Run an isolated depth=1 consult child synchronously for its parent."""
        try:
            await self._run_task(child, None, child.task_id)
        except asyncio.CancelledError:
            await self._deps.ledger.cancel_task_if_open(child.task_id)
            raise
        settled = await self._deps.ledger.get_task(child.task_id)
        if (
            settled is None
            or settled.status != TaskStatus.DONE
            or not settled.summary
        ):
            return None
        return settled.summary

    async def _spawn_handoff_to_main(self, settled: TaskRecord) -> None:
        """Start the queued main handoff child created atomically on settle."""
        if (
            settled.status != TaskStatus.DONE
            or settled.kind == TaskKind.CONSULT
            or settled.report_status != ReportStatus.HANDOFF
            or settled.specialist == SpecialistId.MAIN
        ):
            return
        rerouted = await self._deps.ledger.get_handoff_child(settled.task_id)
        if rerouted is not None and rerouted.status == TaskStatus.QUEUED:
            self._spawn_runner(rerouted, None, rerouted.task_id)

    async def _resolve_dispatch_target(
        self, parent: TaskRecord, spec_id: SpecialistId, goal: str
    ) -> tuple[str, ReplyTarget | None]:
        """Fork a Feishu DM card into a dedicated specialist thread on dispatch."""
        thread_key = parent.thread_key
        reply_target = parent.reply_target
        if (
            thread_key.startswith("feishu:dm:")
            and reply_target is not None
            and reply_target.kind == ReplyKind.FEISHU_CARD
        ):
            banner = f"📋 Dispatched to `{spec_id.value}`: {goal[:120]}"
            parent_bridge = self._bridges.get(parent.session_id)
            card_bridge = (
                parent_bridge.card_bridge
                if isinstance(parent_bridge, UnifiedPreviewBridge)
                else parent_bridge
            )
            if card_bridge is not None:
                card_id = await card_bridge.card.finalize(banner)
            else:
                card_id = await self._deps.feishu_transport.send_card(
                    reply_target.channel_id, banner
                )
            return (
                f"feishu:thread:{card_id}",
                ReplyTarget(kind=ReplyKind.FEISHU_CARD, channel_id=card_id),
            )
        return thread_key, reply_target

    async def _handle_dispatch_tool(
        self, args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        identity = self._deps.runtime.get_identity(ctx.session_id)
        if identity is None or identity.specialist != SpecialistId.MAIN:
            raise ValueError("Only 'main' may call dispatch_task")
        goal = str(args["goal"]).strip()
        if not goal:
            raise ValueError("goal must be non-empty")
        spec_id = SpecialistId(str(args["specialist"]))
        if spec_id not in self._deps.packs and len(self._deps.packs) > 1:
            raise ValueError(f"Specialist '{spec_id.value}' is not configured")
        parent = await self._deps.ledger.get_task(identity.task_id)
        if parent is None:
            raise LookupError("Parent task not found")
        await self._deps.ledger.record_report(
            parent.task_id,
            ReportStatus.DISPATCHED,
            f"Dispatched to {spec_id.value}",
        )
        thread_key, reply_target = await self._resolve_dispatch_target(
            parent, spec_id, goal
        )
        child = await self._deps.ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=parent.task_id,
                origin_event_id=parent.origin_event_id,
                origin_call_id=f"call_{ctx.turn}_{ctx.step}",
                thread_key=thread_key,
                kind=TaskKind.DISPATCH,
                specialist=spec_id,
                depth=0,
                prompt=goal,
                reply_target=reply_target,
            )
        )
        if spec_id in self._deps.packs:
            self._spawn_runner(child, None, None)
        return Completed(
            f"Dispatched task {child.task_id} to {spec_id.value} on {thread_key}",
            concludes_turn=True,
        )

    async def ingest(self, envelope: IngressEnvelope) -> str:
        """Accept an inbound event and route exhaustively by ledger decision."""
        return await self._ingest(envelope, grant_scope=None)

    async def _ingest(
        self, envelope: IngressEnvelope, *, grant_scope: str | None
    ) -> str:
        decision = await self._deps.ledger.accept_ingress(envelope)
        if decision.action == IngressAction.DUPLICATE:
            return decision.task.task_id if decision.task else "duplicate"
        if decision.task is None:
            raise RuntimeError(
                f"Ledger returned {decision.action.value} without task record"
            )
        task = decision.task
        match decision.action:
            case IngressAction.STEER_ACTIVE:
                steered = await self._loop.steer(
                    task.session_id,
                    envelope.prompt,
                    input_id=envelope.event_id,
                )
                if not steered:
                    self._pending_steers.setdefault(task.task_id, []).append(
                        (envelope.event_id, envelope.prompt)
                    )
                return task.task_id
            case IngressAction.RESUME_DECISION:
                if grant_scope is not None:
                    self._deps.runtime.grant_approval(
                        task.session_id, grant_scope, uses=1
                    )
                self._spawn_runner(task, envelope.prompt, envelope.event_id)
                return task.task_id
            case IngressAction.HOLD_BLOCKED:
                return task.task_id
            case IngressAction.START_NEW:
                self._spawn_runner(task, None, envelope.event_id)
                return task.task_id
            case _:
                assert_never(decision.action)

    def _spawn_runner(
        self,
        task: TaskRecord,
        resume_input: str | None,
        input_id: str | None,
    ) -> None:
        bg = asyncio.create_task(self._run_task(task, resume_input, input_id))
        self._bg_tasks.add(bg)
        self._runners[task.task_id] = bg

        def _cleanup(done_task: asyncio.Task[None]) -> None:
            self._bg_tasks.discard(done_task)
            if self._runners.get(task.task_id) is done_task:
                self._runners.pop(task.task_id, None)

        bg.add_done_callback(_cleanup)

    async def _hydrate_prior_messages(
        self, thread_key: str, current_session_id: str
    ) -> tuple[Message, ...]:
        """Load up to 6 recent surface messages from the thread's prior session."""
        prev_sid = await self._deps.ledger.get_thread_last_session(thread_key)
        if not prev_sid or prev_sid == current_session_id:
            return ()
        events = await self._deps.store.load_surface(prev_sid)
        msgs = [
            Message(role=role, content=content)
            for _, _, role, content in iter_surface_messages(events)
        ]
        return tuple(msgs[-6:])

    def _assemble_runtime_and_config(
        self,
        task: TaskRecord,
        pack: SpecialistPack,
        prior_msgs: tuple[Message, ...],
    ) -> tuple[ToolRuntime, LoopConfig]:
        """Build allowlist-scoped runtime, skill_view bridge, and LoopConfig."""
        configured = (self._deps.specialist_tools or {}).get(
            str(task.specialist)
        )
        if configured:
            registered = {spec.name for spec in self._deps.runtime.catalog()}
            allowed = frozenset(t for t in configured if t in registered)
        else:
            allowed = pack.tools
        if task.kind == TaskKind.CONSULT:
            allowed = frozenset(
                t for t in allowed if t not in CONSULT_FORBIDDEN_TOOLS
            )
        identity = SessionIdentity(
            session_id=task.session_id,
            task_id=task.task_id,
            specialist=task.specialist,
            kind=task.kind,
            depth=task.depth,
        )
        scoped: ToolRuntime = self._deps.runtime.scope(identity, allowed)
        frozen_sys = self._prefixes.assemble(
            session_id=task.session_id,
            specialist=str(task.specialist),
            base_system_prompt=pack.loop_config.system_prompt,
            red_lines=self._deps.red_lines,
        )
        loop_cfg = replace(
            pack.loop_config,
            system_prompt=frozen_sys,
            bootstrap_messages=prior_msgs,
        )
        if pack.skill_registry is not None:
            skill_reg = ToolRegistry()
            skill_reg.register(SKILL_VIEW_SPEC, skill_view(pack.skill_registry))
            scoped = CompositeToolRuntime([scoped, skill_reg])
            meta = "\n".join(
                f"- {s.name}: {s.description}"
                for s in pack.skill_registry.list()
            )
            loop_cfg = replace(
                loop_cfg,
                system_prompt=f"{loop_cfg.system_prompt}\n\nAvailable Skills:\n{meta}",
            )
        wrapped = with_result_reads(
            scoped, self._deps.store, loop_cfg.tool_result_bytes
        )
        mcp_configs = (
            ()
            if task.kind == TaskKind.CONSULT
            else (self._deps.specialist_mcp_configs or {}).get(
                str(task.specialist), ()
            )
        )
        managed = (
            (CompositeToolRuntime.from_configs(mcp_configs),)
            if mcp_configs
            else ()
        )
        return (
            self._deps.runtime.wrap_outermost(
                wrapped, identity, managed_runtimes=managed
            ),
            loop_cfg,
        )

    async def _drain_initial_prompt(
        self, task: TaskRecord, resume_input: str | None
    ) -> str:
        base = resume_input if resume_input is not None else task.prompt
        queued = self._pending_steers.pop(task.task_id, [])
        body = (
            "\n\n".join([base, *(text for _, text in queued)])
            if queued
            else base
        )
        if self._deps.memory_dir is None:
            return body
        thread = await self._deps.ledger.get_thread(task.thread_key)
        source = (
            thread.source
            if thread is not None
            else task.thread_key.split(":", 1)[0]
        )
        header = format_soft_awareness(
            SoftAwareness(
                specialist=str(task.specialist),
                source=source,
                workspace=(
                    thread.workspace or "" if thread is not None else ""
                ),
            )
        )
        return f"{header}\n{body}"

    def _new_card_bridge(
        self, task: TaskRecord, *, card_id: str | None = None
    ) -> PreviewProgressBridge | None:
        target = task.reply_target
        if target is None or target.kind != ReplyKind.FEISHU_CARD:
            return None
        on_cb = self._deps.on_feishu_card_created

        async def _on_card_created(created_card_id: str) -> None:
            await self._deps.ledger.set_live_card_id(
                task.task_id, created_card_id
            )
            if on_cb is not None:
                on_cb(task.thread_key, created_card_id)

        card = LiveStatusCardSession(
            transport=self._deps.feishu_transport,
            channel_id=target.channel_id,
            thread_key=task.thread_key,
            clock=self._deps.clock,
            card_id=card_id,
            on_card_created=_on_card_created,
        )
        return PreviewProgressBridge(card)

    def _with_event_bridge(
        self,
        task: TaskRecord,
        card_bridge: PreviewProgressBridge | None,
    ) -> PreviewProgressBridge | UnifiedPreviewBridge | None:
        if self._deps.event_bus is not None:
            return UnifiedPreviewBridge(
                bus=self._deps.event_bus,
                thread_key=task.thread_key,
                task_id=task.task_id,
                session_id=task.session_id,
                specialist=str(task.specialist),
                card_bridge=card_bridge,
            )
        return card_bridge

    async def _start_task_bridge(
        self, task: TaskRecord
    ) -> PreviewProgressBridge | UnifiedPreviewBridge | None:
        card_bridge = self._new_card_bridge(task)
        if card_bridge is not None:
            await card_bridge.card.emit_progress(
                f"⏳ `{task.specialist}` thinking..."
            )
        bridge = self._with_event_bridge(task, card_bridge)
        if bridge is not None:
            self._bridges[task.session_id] = bridge
        return bridge

    async def _notify_task_failure(
        self,
        task_id: str,
        error: str,
        bridge: PreviewProgressBridge | UnifiedPreviewBridge | None = None,
    ) -> None:
        latest = await self._deps.ledger.get_task(task_id)
        if latest is None:
            return
        try:
            await TaskDeliveryOwner(
                latest, self._deps, bridge
            ).notify_failure(error)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to notify task failure %s: %s", task_id, exc)

    async def _run_task(
        self,
        task: TaskRecord,
        resume_input: str | None,
        input_id: str | None,
    ) -> None:
        """Execute one task turn end-to-end and trigger post-settle handoff."""
        current = await self._deps.ledger.get_task(task.task_id)
        if current is None or current.status == TaskStatus.FAILED:
            return
        pack = _lookup_pack(self._deps.packs, task.specialist)
        if pack is None:
            await self._deps.ledger.set_task_status(
                task.task_id, TaskStatus.FAILED
            )
            await self._notify_task_failure(
                task.task_id, "Specialist pack is unavailable"
            )
            return
        await self._deps.ledger.set_task_status(
            task.task_id, TaskStatus.RUNNING
        )
        bridge = await self._start_task_bridge(task)
        prior = (
            ()
            if task.kind == TaskKind.CONSULT
            else await self._hydrate_prior_messages(
                task.thread_key, task.session_id
            )
        )
        tools, loop_cfg = self._assemble_runtime_and_config(task, pack, prior)
        provider = (
            self._deps.provider_resolver(str(task.specialist))
            if self._deps.provider_resolver is not None
            else self._deps.provider
        )
        ctx = TurnContext(
            session_id=task.session_id,
            initial_input=await self._drain_initial_prompt(task, resume_input),
            config=loop_cfg,
            store=self._deps.store,
            provider=provider,
            tools=tools,
            delivery=TaskDeliveryOwner(task, self._deps, bridge),
            input_id=input_id or task.origin_event_id or task.task_id,
            preview=bridge,
        )
        outcome = await self._execute_turn_safely(task.task_id, ctx, bridge)
        latest = await self._finalize_non_delivered_outcome(
            task.task_id,
            outcome.status,
            bridge=bridge,
            error=outcome.error or "",
        )
        if latest is not None:
            await self._spawn_handoff_to_main(latest)

    async def _execute_turn_safely(
        self,
        task_id: str,
        ctx: TurnContext,
        bridge: PreviewProgressBridge | UnifiedPreviewBridge | None,
    ) -> TurnOutcome:
        """Run nextloop turn, mark FAILED on unhandled crash, and always clean up."""
        self._live_prefix_sessions.add(ctx.session_id)
        try:
            if isinstance(ctx.tools, OutermostToolRuntime):
                await ctx.tools.start()
            return await self._loop.run(ctx)
        except (asyncio.CancelledError, Exception) as exc:
            await self._deps.ledger.set_task_status(task_id, TaskStatus.FAILED)
            await self._notify_task_failure(
                task_id, f"{type(exc).__name__}: {exc}", bridge
            )
            raise
        finally:
            self._bridges.pop(ctx.session_id, None)
            self._pending_steers.pop(task_id, None)
            try:
                if bridge is not None:
                    await bridge.flush()
            finally:
                try:
                    if isinstance(ctx.tools, OutermostToolRuntime):
                        await ctx.tools.close()
                finally:
                    latest = await self._deps.ledger.get_task(task_id)
                    if latest is None or latest.status in (
                        TaskStatus.FAILED,
                        TaskStatus.INTERRUPTED,
                    ):
                        self._release_prefix(ctx.session_id)
                    elif latest.status == TaskStatus.DONE:
                        self._complete_prefix(ctx.session_id)
                    if latest is not None and latest.status in (
                        TaskStatus.DONE,
                        TaskStatus.FAILED,
                    ):
                        self._deps.runtime.cleanup_session(ctx.session_id)
                    else:
                        self._deps.runtime.cleanup_execution(ctx.session_id)

    async def _finalize_non_delivered_outcome(
        self,
        task_id: str,
        status: TurnStatus,
        *,
        bridge: PreviewProgressBridge | UnifiedPreviewBridge | None = None,
        error: str = "",
    ) -> TaskRecord | None:
        latest = await self._deps.ledger.get_task(task_id)
        if latest is None or latest.status != TaskStatus.RUNNING:
            return latest
        next_status = {
            TurnStatus.APPROVAL_PENDING: TaskStatus.NEED_DECISION,
            TurnStatus.BLOCKED: TaskStatus.BLOCKED,
            TurnStatus.DELIVERY_UNKNOWN: TaskStatus.BLOCKED,
            TurnStatus.CANCELLED: TaskStatus.FAILED,
            TurnStatus.FAILED: TaskStatus.FAILED,
        }.get(status)
        if next_status is not None:
            await self._deps.ledger.set_task_status(task_id, next_status)
            if next_status in (TaskStatus.FAILED, TaskStatus.INTERRUPTED):
                self._release_prefix(latest.session_id)
            if next_status == TaskStatus.FAILED:
                self._deps.runtime.cleanup_session(latest.session_id)
                await self._notify_task_failure(
                    task_id, error or f"Turn {status.value}", bridge
                )
        return None

    async def _recover_running_task(self, task: TaskRecord) -> str:
        """Attempt nextloop redelivery for one interrupted RUNNING task."""
        card_bridge = (
            self._new_card_bridge(task, card_id=task.live_card_id)
            if task.live_card_id
            else None
        )
        bridge = self._with_event_bridge(task, card_bridge)
        try:
            outcome = await self._loop.recover(
                task.session_id,
                self._deps.store,
                TaskDeliveryOwner(task, self._deps, bridge),
                force=True,
            )
        except Exception:
            logger.exception(
                "Failed to recover running task %s (session %s)",
                task.task_id,
                task.session_id,
            )
            await self._deps.ledger.set_task_status(
                task.task_id, TaskStatus.FAILED
            )
            return "failed"
        if outcome.delivered_final_ids:
            return "redelivered"
        if outcome.delivery_unknown_final_ids:
            await self._deps.ledger.set_task_status(
                task.task_id, TaskStatus.BLOCKED
            )
            return "blocked"
        await self._deps.ledger.set_task_status(
            task.task_id, TaskStatus.INTERRUPTED
        )
        self._release_prefix(task.session_id)
        await self._emit_state_sync(
            thread_key=task.thread_key,
            task=task,
            state="interrupted",
            source="system",
            detail={"resumable": True},
        )
        return "failed"

    async def _resume_queued_online(self, task: TaskRecord) -> bool:
        if (
            task.kind == TaskKind.CONSULT
            or task.specialist not in self._deps.packs
        ):
            await self._deps.ledger.set_task_status(
                task.task_id, TaskStatus.FAILED
            )
            return False
        self._spawn_runner(task, None, task.origin_event_id or task.task_id)
        return True

    async def _fail_orphan_consult(self, task: TaskRecord) -> bool:
        if task.kind != TaskKind.CONSULT:
            return False
        await self._deps.ledger.set_task_status(task.task_id, TaskStatus.FAILED)
        return True

    async def _recover(self, *, resume_queued: bool) -> RecoverySummary:
        """Two-phase recovery: settle RUNNING tasks, then handle QUEUED."""
        initial = await self._deps.ledger.list_unfinished_tasks()
        running = [t for t in initial if t.status == TaskStatus.RUNNING]
        outcomes = [await self._recover_running_task(t) for t in running]
        redelivered = outcomes.count("redelivered")
        failed_int = outcomes.count("failed")
        remaining = await self._deps.ledger.list_unfinished_tasks()
        queued = [t for t in remaining if t.status == TaskStatus.QUEUED]
        if resume_queued:
            resumed = sum(
                [await self._resume_queued_online(t) for t in queued]
            )
            return RecoverySummary(redelivered, failed_int, resumed)
        orphans = sum([await self._fail_orphan_consult(t) for t in queued])
        return RecoverySummary(redelivered, failed_int + orphans, 0)

    async def recover(self) -> RecoverySummary:
        """Online startup recovery: redeliver RUNNING tasks and resume QUEUED."""
        return await self._recover(resume_queued=True)

    async def recover_offline(self) -> RecoverySummary:
        """Offline recovery: settle RUNNING and orphan consults without LLM."""
        return await self._recover(resume_queued=False)

    async def resume_interrupted(
        self, thread_key: str, *, note: str = ""
    ) -> str | None:
        """One-click resume for the latest INTERRUPTED task on thread_key."""
        interrupted = await self._deps.ledger.get_latest_interrupted_task(
            thread_key
        )
        if interrupted is None:
            return None
        thread = await self._deps.ledger.get_thread(thread_key)
        await self._deps.ledger.set_task_status(
            interrupted.task_id, TaskStatus.FAILED
        )
        suffix = f"\n[续跑补充] {note.strip()}" if note.strip() else ""
        prompt = (
            f"[从中断任务 {interrupted.task_id} 续跑] "
            f"{interrupted.prompt}{suffix}"
        )
        return await self.ingest(
            IngressEnvelope(
                event_id=f"resume:{interrupted.task_id}:{time.time_ns()}",
                source=(
                    thread.source
                    if thread is not None
                    else thread_key.split(":", 1)[0]
                ),
                thread_key=thread_key,
                prompt=prompt,
                reply_target=interrupted.reply_target
                or ReplyTarget(ReplyKind.WEB_ONLY),
                requested_specialist=str(interrupted.specialist),
                requested_workspace=(
                    thread.workspace if thread is not None else None
                ),
            )
        )

    async def _emit_state_sync(
        self,
        *,
        thread_key: str,
        task: TaskRecord | None,
        state: str,
        source: str,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        if self._deps.event_bus is None:
            return
        await self._deps.event_bus.emit(
            thread_key=thread_key,
            task_id=task.task_id if task is not None else "",
            session_id=task.session_id if task is not None else "",
            specialist=str(task.specialist) if task is not None else "",
            kind="state_sync",
            payload={"state": state, "source": source, **dict(detail or {})},
        )

    async def _control_stop(self, action: ControlAction) -> dict[str, Any]:
        active = await self._deps.ledger.get_active_task(action.thread_key)
        stopped = await self.stop(action.thread_key)
        if stopped:
            await self._emit_state_sync(
                thread_key=action.thread_key,
                task=active,
                state="stopped",
                source=action.source,
            )
        return {"ok": stopped, "action": "stop"}

    async def _control_archive(self, action: ControlAction) -> dict[str, Any]:
        thread = await self._deps.ledger.get_thread(action.thread_key)
        archived = await self._deps.ledger.archive_thread(action.thread_key)
        if archived:
            if thread is not None and thread.last_session_id:
                self._release_prefix(thread.last_session_id)
            await self._emit_state_sync(
                thread_key=action.thread_key,
                task=None,
                state="archived",
                source=action.source,
            )
        return {"ok": archived, "action": "archive"}

    async def _control_steer(self, action: ControlAction) -> dict[str, Any]:
        active = await self._deps.ledger.get_active_task(action.thread_key)
        if active is None or not action.text:
            return {"ok": False, "action": "steer"}
        steered = await self._loop.steer(active.session_id, action.text)
        if not steered:
            self._pending_steers.setdefault(active.task_id, []).append(
                (f"steer:{action.source}", action.text)
            )
        await self._emit_state_sync(
            thread_key=action.thread_key,
            task=active,
            state="steered",
            source=action.source,
            detail={"text": action.text},
        )
        return {"ok": True, "action": "steer", "task_id": active.task_id}

    async def _control_decide(self, action: ControlAction) -> dict[str, Any]:
        decision = action.decision.lower()
        active = await self._deps.ledger.get_active_task(action.thread_key)
        validation_error = _decision_validation_error(action, active)
        if validation_error is not None:
            return validation_error
        assert active is not None
        approval_scope = active.pending_approval_scope
        approval_id = action.approval_id
        if approval_id in ("", "default"):
            approval_id = active.task_id
        note = action.text or action.decision or "approved"
        if decision == "reject":
            await self.stop(action.thread_key)
            await self._emit_state_sync(
                thread_key=action.thread_key,
                task=active,
                state="decided",
                source=action.source,
                detail={
                    "approval_id": approval_id,
                    "decision": "reject",
                    "note": note,
                },
            )
            return {
                "ok": True,
                "action": "decide",
                "decision": "reject",
                "task_id": active.task_id,
            }
        resumed = await self._ingest(
            IngressEnvelope(
                event_id=(
                    f"decide:{action.source}:{active.task_id}:"
                    f"{approval_id}"
                ),
                source=action.source,
                thread_key=action.thread_key,
                prompt=f"[Decision from {action.source}: {note}]",
                reply_target=active.reply_target
                or ReplyTarget(ReplyKind.WEB_ONLY),
                actor_id=action.actor_id,
            ),
            grant_scope=approval_scope or None,
        )
        await self._emit_state_sync(
            thread_key=action.thread_key,
            task=active,
            state="decided",
            source=action.source,
            detail={
                "approval_id": approval_id,
                "decision": action.decision,
                "note": note,
            },
        )
        return {"ok": True, "action": "decide", "task_id": resumed}

    async def _control_send(self, action: ControlAction) -> dict[str, Any]:
        if not action.text:
            return {"ok": False, "action": "send"}
        tid = await self.ingest(
            IngressEnvelope(
                event_id=(
                    f"ctl:{action.source}:{action.thread_key}:{time.time_ns()}"
                ),
                source=action.source,
                thread_key=action.thread_key,
                prompt=action.text,
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                actor_id=action.actor_id,
            )
        )
        return {"ok": True, "action": "send", "task_id": tid}

    async def apply_control(self, action: ControlAction) -> dict[str, Any]:
        """Execute a unified ControlAction and broadcast state_sync."""
        handlers = {
            ControlActionKind.STOP: self._control_stop,
            ControlActionKind.ARCHIVE: self._control_archive,
            ControlActionKind.STEER: self._control_steer,
            ControlActionKind.DECIDE: self._control_decide,
            ControlActionKind.SEND: self._control_send,
        }
        return await handlers[action.action](action)

    async def stop(self, thread_key: str) -> bool:
        """Cancel the active task and its open children on thread_key."""
        active = await self._deps.ledger.get_active_task(thread_key)
        if active is None:
            return False
        children = await self._deps.ledger.list_open_children(active.task_id)
        for ch in children:
            await self._loop.cancel(ch.session_id, "user_stop")
        cancelled = await self._loop.cancel(active.session_id, "user_stop")
        if not cancelled:
            runner = self._runners.get(active.task_id)
            if runner is not None and not runner.done():
                runner.cancel()
        await self._deps.ledger.cancel_task_if_open(active.task_id)
        return True

    async def drain(self) -> None:
        """Await all spawned runners, then surface unexpected failures."""
        failures: list[BaseException] = []
        while self._bg_tasks:
            pending = tuple(self._bg_tasks)
            await asyncio.gather(*pending, return_exceptions=True)
            self._bg_tasks.difference_update(pending)
            for runner in pending:
                if runner.cancelled():
                    continue
                exc = runner.exception()
                if exc is not None and not isinstance(
                    exc, asyncio.CancelledError
                ):
                    failures.append(exc)
        if len(failures) == 1:
            raise failures[0]
        if failures:
            ordinary = [exc for exc in failures if isinstance(exc, Exception)]
            if len(ordinary) == len(failures):
                raise ExceptionGroup("Background task runners failed", ordinary)
            raise BaseExceptionGroup("Background task runners failed", failures)

    async def close(self) -> None:
        """Cancel and await all background runners during shutdown."""
        for bg in tuple(self._bg_tasks):
            bg.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        sessions = self._live_prefix_sessions.union(
            self._completed_prefix_sessions
        )
        for session_id in sessions:
            self._release_prefix(session_id)
