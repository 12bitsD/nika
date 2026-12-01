"""Scheduler dependency contracts and externally visible task delivery."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nextloop import EventStore, FinalMessage, ModelProvider, ToolConfig

from .contracts import (
    ControlAction,
    DispatchMode,
    OutputEventKind,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from .db import NikaLedger
from .events import OutputEventBus, UnifiedPreviewBridge
from .feishu import (
    ActionCardTransport,
    CardMeta,
    CardState,
    FeishuTransport,
    PreviewProgressBridge,
)
from .ledger_records import (
    APPROVAL_SCOPES,
    SettlePolicy,
    TaskRecord,
    ThreadRecord,
)
from .packs import SpecialistPack
from .pocket import PocketCallbackNotice
from .tools import NikaToolRuntime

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
    clock: Callable[[], float] = time.monotonic
    provider_resolver: Callable[[str], ModelProvider] | None = None
    on_feishu_card_created: Callable[[str, str], None] | None = None
    specialist_tools: Mapping[str, frozenset[str]] | None = None
    specialist_mcp_configs: Mapping[str, Sequence[ToolConfig]] | None = None
    tool_disclosure: str | bool = "auto"
    dispatch_mode: DispatchMode = DispatchMode.HANDOFF


@dataclass(frozen=True)
class RecoverySummary:
    """Counts produced by online or offline startup recovery."""

    redelivered: int
    failed_interrupted: int
    resumed_queued: int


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
    if active is None and action.approval_id not in ("", "default"):
        return {
            "ok": False,
            "action": "decide",
            "error": "invalid_approval_id",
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

    def _alert_reason(
        self, session_id: str, report_status: ReportStatus | None
    ) -> str:
        if self._deps.runtime.is_cloud_locked(session_id):
            return "cloud_locked"
        if report_status in (ReportStatus.NEED_DECISION, ReportStatus.BLOCKED):
            return report_status.value
        return ""

    async def _emit_final_event(
        self,
        task: TaskRecord,
        message: FinalMessage,
        *,
        text: str,
        alert_reason: str,
    ) -> None:
        if self._deps.event_bus is None:
            return
        ev_kind: OutputEventKind = (
            "need_decision"
            if task.report_status == ReportStatus.NEED_DECISION
            else "final"
        )
        await self._deps.event_bus.emit(
            thread_key=task.thread_key,
            task_id=task.task_id,
            session_id=task.session_id,
            specialist=str(task.specialist),
            kind=ev_kind,
            payload={
                "text": text,
                "final_message_id": message.final_message_id,
                "alert_reason": alert_reason,
                "approval_id": task.task_id,
            },
        )

    async def _emit_child_report(self, task: TaskRecord, text: str) -> None:
        if self._deps.event_bus is None:
            return
        await self._deps.event_bus.emit(
            thread_key=task.thread_key,
            task_id=task.task_id,
            session_id=task.session_id,
            specialist=str(task.specialist),
            kind="agent_report",
            payload={
                "text": text,
                "report_status": (
                    task.report_status.value if task.report_status else "done"
                ),
            },
        )

    def _is_orchestrated_child(
        self, task: TaskRecord, thread: ThreadRecord | None
    ) -> bool:
        return (
            self._deps.dispatch_mode == DispatchMode.ORCHESTRATE
            and task.kind == TaskKind.DISPATCH
            and (thread is None or thread.active_task_id != task.task_id)
        )

    async def _deliver_output(
        self,
        task: TaskRecord,
        message: FinalMessage,
        *,
        text: str,
        alert_reason: str,
        orchestrated_child: bool,
    ) -> None:
        if orchestrated_child:
            await self._emit_child_report(task, text)
            if task.report_status == ReportStatus.NEED_DECISION:
                await self._emit_final_event(
                    task, message, text=text, alert_reason=alert_reason
                )
            return
        handed_over = task.report_status in (
            ReportStatus.HANDOFF,
            ReportStatus.DISPATCHED,
        )
        if task.kind == TaskKind.CONSULT:
            return
        if (
            task.specialist == SpecialistId.MAIN
            and task.report_status == ReportStatus.HANDOFF
            and task.handoff_target
        ):
            await self._send_external(
                task, f"↪ 转交 `{task.handoff_target}`：{text}", alert_reason
            )
        elif not handed_over:
            await self._send_external(task, text, alert_reason)
            await self._emit_final_event(
                task, message, text=text, alert_reason=alert_reason
            )

    def _settle_policy(
        self, task: TaskRecord, *, orchestrated_child: bool
    ) -> SettlePolicy:
        peer_handoff = (
            task.report_status == ReportStatus.HANDOFF
            and bool(task.handoff_target)
            and task.handoff_target != SpecialistId.MAIN.value
        )
        return SettlePolicy(
            release_thread=not orchestrated_child,
            promote_handoff=orchestrated_child and peer_handoff,
            reuse_resident_session=(
                self._deps.dispatch_mode == DispatchMode.ORCHESTRATE
            ),
        )

    async def deliver(self, message: FinalMessage) -> None:
        """Flush progress card, append receipts, send externally, and settle DB."""
        if self._bridge is not None:
            await self._bridge.flush()
        latest = await self._deps.ledger.get_task(self._task.task_id)
        if latest is None:
            raise LookupError(f"Task missing on delivery: {self._task.task_id}")
        receipts = self._deps.runtime.get_wiki_receipts(latest.session_id)
        alert_reason = self._alert_reason(
            latest.session_id, latest.report_status
        )
        text = _append_missing_receipts(
            latest.summary or message.content, receipts
        )
        thread = await self._deps.ledger.get_thread(latest.thread_key)
        child = self._is_orchestrated_child(latest, thread)
        await self._deliver_output(
            latest,
            message,
            text=text,
            alert_reason=alert_reason,
            orchestrated_child=child,
        )
        await self._deps.ledger.settle_delivered(
            latest.task_id,
            message.final_message_id,
            text,
            policy=self._settle_policy(latest, orchestrated_child=child),
        )
        source = getattr(thread, "source", latest.thread_key.split(":", 1)[0])
        await self._deps.ledger.upsert_trace_fts(
            task_id=latest.task_id,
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
            await self._send_external(self._task, text, "failed", failure=True)

    async def _resolve_card_decision(
        self, task: TaskRecord, *, failure: bool
    ) -> tuple[str, str]:
        if failure:
            return CardState.ERROR, ""
        if task.report_status == ReportStatus.NEED_DECISION:
            return CardState.NEED_DECISION, task.task_id
        if self._deps.dispatch_mode == DispatchMode.ORCHESTRATE:
            pending = await self._deps.ledger.get_latest_need_decision_task(
                task.thread_key
            )
            if pending is not None:
                return CardState.NEED_DECISION, pending.task_id
        return CardState.FINAL, ""

    async def _send_feishu_card(
        self,
        task: TaskRecord,
        target: ReplyTarget,
        text: str,
        *,
        failure: bool,
    ) -> None:
        state, approval_id = await self._resolve_card_decision(
            task, failure=failure
        )
        card_bridge = self._card_bridge()
        if (
            card_bridge is not None
            and not card_bridge.card.is_finalized
            and not card_bridge.card.degraded
        ):
            if card_bridge.can_finalize():
                await card_bridge.card.finalize(
                    text, state=state, approval_id=approval_id
                )
            else:
                await card_bridge.card.emit_progress(
                    f"✓ [{task.specialist}] {state}"
                )
            return
        if isinstance(self._deps.feishu_transport, ActionCardTransport):
            await self._deps.feishu_transport.send_action_card(
                target.channel_id,
                text,
                meta=CardMeta(
                    thread_key=task.thread_key,
                    state=state,
                    approval_id=approval_id,
                ),
            )
        else:
            await self._deps.feishu_transport.send_card(target.channel_id, text)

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
