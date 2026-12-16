"""Scheduler dependency contracts and externally visible task delivery."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nextloop import (
    EventStore,
    FinalMessage,
    ModelProvider,
    ToolConfig,
    utc_now,
)

from nika.contracts import (
    TASK_TERMINAL_STATUSES,
    ApprovalScope,
    ControlAction,
    OutputEventKind,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.core.attachments import (
    MAX_ATTACHMENT_BYTES,
    AttachmentStore,
    probe_image_dimensions,
)
from nika.core.context_meter import CONTEXT_METERS
from nika.core.progress import (
    ApprovalBrief,
    PreviewProgressBridge,
    build_approval_brief,
    encode_waiting_approval,
    latest_turn_telemetry,
    specialist_label,
    telemetry_from_traces,
)
from nika.core.tools import NikaToolRuntime
from nika.im.feishu import (
    ActionCardTransport,
    CardMeta,
    CardState,
    CardSyncPort,
    FeishuTransport,
    IdempotentCardTransport,
    OutboundMediaTransport,
    supports_remote_dedup,
)
from nika.im.outbound import (
    collect_outbound_files,
    guess_outbound_mime,
    is_native_feishu_image,
    rewrite_local_links,
)
from nika.im.pocket import PocketCallbackNotice
from nika.outbox_policy import classify_outbox_failure
from nika.skills.packs import SpecialistPack
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import (
    APPROVAL_SCOPES,
    OutboxRecord,
    SettlePolicy,
    TaskRecord,
)

from .events import OutputEventBus, UnifiedPreviewBridge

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
    pocket_callback_sender: Callable[[PocketCallbackNotice], Any] | None = None
    event_bus: OutputEventBus | None = None
    memory_dir: Path | None = None
    clock: Callable[[], float] = time.monotonic
    provider_resolver: Callable[[str], ModelProvider] | None = None
    on_feishu_card_created: Callable[[str, str], None] | None = None
    on_outbox_retry: Callable[[], None] | None = None
    feishu_card_sync: CardSyncPort | None = None
    attachments: AttachmentStore | None = None
    outbound_roots: Sequence[Path] = ()
    specialist_tools: Mapping[str, frozenset[str]] | None = None
    specialist_mcp_configs: Mapping[str, Sequence[ToolConfig]] | None = None
    tool_disclosure: str | bool = "auto"
    skill_roots: Sequence[Path] = ()
    skill_admin: Any | None = None
    workspace_roots: Sequence[Path] = ()
    worktrees: Any | None = None
    task_memory: Any | None = None
    skill_routing: Any | None = None
    skills_config: Any | None = None


@dataclass(frozen=True)
class RecoverySummary:
    """Counts produced by online or offline startup recovery."""

    redelivered: int
    failed_interrupted: int
    resumed_queued: int


def _reply_dest(target: ReplyTarget) -> str:
    if target.thread_id:
        return target.channel_id
    reply_to = str(target.metadata.get("reply_to_message_id", "")).strip()
    return reply_to or target.channel_id


def failure_or_pending(task: TaskRecord) -> bool:
    # BLOCKED is intentionally excluded: blocked alerts still need outbound delivery.
    return task.status in (
        TaskStatus.FAILED,
        TaskStatus.NEED_DECISION,
        TaskStatus.INTERRUPTED,
    )


def _append_missing_receipts(text: str, receipts: Sequence[str]) -> str:
    """Guarantee Wiki commit receipts appear in the delivered reply."""
    missing = [rec for rec in receipts if rec not in text]
    return "\n\n".join([text.rstrip(), *missing]) if missing else text


def _decision_validation_error(
    action: ControlAction, active: TaskRecord | None
) -> dict[str, Any] | None:
    decision = action.decision.lower()
    is_plan_scope = (
        active is not None
        and active.pending_approval_scope == ApprovalScope.PLAN_APPROVAL.value
    )
    allowed_decisions = (
        ("approve", "reject", "revise")
        if is_plan_scope
        else (
            "approve",
            "reject",
        )
    )
    if decision not in allowed_decisions:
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


def _is_watch_delivery(task: TaskRecord) -> bool:
    return task.thread_key.startswith(("cron:", "watch:")) or bool(
        task.watch_id
    )


def _is_feishu_target(target: ReplyTarget | None) -> bool:
    return target is not None and target.kind in (
        ReplyKind.FEISHU_CARD,
        ReplyKind.FEISHU_COMMENT,
    )


class TaskDeliveryOwner:
    """Single-flight delivery sink bridging nextloop FinalMessage to channels."""

    def __init__(
        self,
        task: TaskRecord,
        deps: SchedulerDeps,
        bridge: PreviewProgressBridge | UnifiedPreviewBridge | None = None,
        *,
        offline: bool = False,
    ) -> None:
        self._task = task
        self._deps = deps
        self._bridge = bridge
        self._offline = offline
        self._final_message_id = ""
        self._outbox_kind = "final"
        self._attachment_labels: list[str] = []

    async def _trace_assets(self, session_id: str) -> tuple[str, ...]:
        from nextloop import ToolCallTrace, project_traces

        from nika.core.progress import latest_turn_events

        try:
            surface = latest_turn_events(
                await self._deps.store.load_surface(session_id)
            )
            traces = project_traces(surface)
        except Exception:  # noqa: BLE001
            return ()
        return tuple(
            asset
            for tr in traces
            if isinstance(tr, ToolCallTrace)
            for asset in tr.assets
        )

    async def _send_feishu_media(
        self,
        target: ReplyTarget,
        path: Path,
        data: bytes,
        mime: str,
        *,
        attachment_id: str = "",
    ) -> None:
        if self._offline:
            return
        tx = self._deps.feishu_transport
        if not isinstance(tx, OutboundMediaTransport):
            return
        dest = _reply_dest(target)
        digest = hashlib.sha256(data).hexdigest()[:16]
        msg_id = self._final_message_id or "pending"
        meta_json = json.dumps(
            {
                "attachment_id": attachment_id,
                "filename": path.name,
                "mime": mime,
            },
            ensure_ascii=False,
        )

        async def _send_one(_key: str) -> str:
            if is_native_feishu_image(path.name, mime):
                return await tx.send_image(dest, data, path.name)
            return await tx.send_file(dest, data, path.name, mime)

        media_key = f"feishu_media:{self._task.task_id}:{msg_id}:{digest}"
        await self._send_via_outbox(
            self._task,
            idempotency_key=media_key,
            target=target,
            chunk_index=-1,
            text=meta_json,
            send_fn=_send_one,
        )

    async def _publish_outbound(self, task: TaskRecord, text: str) -> str:
        store = self._deps.attachments
        roots = tuple(self._deps.outbound_roots)
        if store is None or not roots:
            return text
        assets = await self._trace_assets(task.session_id)
        files = collect_outbound_files(
            text, assets, allowed_roots=roots, max_bytes=MAX_ATTACHMENT_BYTES
        )
        if not files:
            return text
        url_by_path: dict[str, str] = {}
        for path in files:
            data = path.read_bytes()
            mime = guess_outbound_mime(path)
            ref = store.save_bytes(task.session_id, path.name, mime, data)
            url = f"/api/attachments/{ref.attachment_id}"
            url_by_path[str(path)] = url
            self._attachment_labels.append(f"📎 {path.name}")
            if self._deps.event_bus is not None:
                dims = (
                    await asyncio.to_thread(probe_image_dimensions, data)
                    if ref.kind == "image"
                    else None
                )
                await self._deps.event_bus.emit(
                    thread_key=task.thread_key,
                    task_id=task.task_id,
                    session_id=task.session_id,
                    specialist=str(task.specialist),
                    kind="attachment",
                    payload={
                        "attachment_id": ref.attachment_id,
                        "url": url,
                        "filename": ref.filename,
                        "mime_type": mime,
                        "size_bytes": ref.size_bytes,
                        **(
                            {"width": dims[0], "height": dims[1]}
                            if dims is not None
                            else {}
                        ),
                    },
                )
            target = task.reply_target
            is_card = (
                target is not None and target.kind == ReplyKind.FEISHU_CARD
            )
            if is_card and target is not None:
                try:
                    await self._send_feishu_media(
                        target,
                        path,
                        data,
                        mime,
                        attachment_id=ref.attachment_id,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "Outbound Feishu media failed for %s: %s", path, exc
                    )
        return rewrite_local_links(text, url_by_path)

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
        live_approval: ApprovalBrief | None = None,
    ) -> None:
        if self._deps.event_bus is None:
            return
        ev_kind: OutputEventKind = (
            "need_decision"
            if task.report_status == ReportStatus.NEED_DECISION
            else "final"
        )
        if await self._deps.ledger.has_output_event(task.task_id, ev_kind):
            return
        brief = ApprovalBrief()
        if ev_kind == "need_decision":
            brief = live_approval or await build_approval_brief(
                task, self._deps.store
            )
        telemetry, ttft_ms = await self._final_telemetry(task)
        context_snap = CONTEXT_METERS.snapshot_cached(
            task.session_id, specialist=str(task.specialist)
        )
        payload: dict[str, Any] = {
            "text": text,
            "final_message_id": message.final_message_id,
            "alert_reason": alert_reason,
            "approval_id": task.task_id,
            "approval_brief": brief.as_payload(),
            "telemetry": telemetry,
            "context": context_snap,
        }
        if ttft_ms is not None:
            payload["ttft_ms"] = ttft_ms
        await self._deps.event_bus.emit(
            thread_key=task.thread_key,
            task_id=task.task_id,
            session_id=task.session_id,
            specialist=str(task.specialist),
            kind=ev_kind,
            payload=payload,
        )

    async def _final_telemetry(
        self, task: TaskRecord
    ) -> tuple[str, float | None]:
        from nextloop import TurnTrace, project_traces

        loader = getattr(self._deps.store, "load_recovery", None)
        if loader is None:
            loader = self._deps.store.load_surface
        try:
            events = await loader(task.session_id)
            traces = project_traces(events)
        except Exception:  # noqa: BLE001
            logger.debug("Turn telemetry unavailable", exc_info=True)
            return "", None
        CONTEXT_METERS.fold_events(task.session_id, events)
        telemetry = telemetry_from_traces(
            traces, elapsed_ms=self._bridge_elapsed_ms()
        )
        turn = max(
            (t.turn for t in traces if isinstance(t, TurnTrace)), default=0
        )
        _step_ms, ttft_ms = (
            CONTEXT_METERS.ttft_for(task.session_id, turn, 1)
            if turn > 0
            else (None, None)
        )
        if ttft_ms is None:
            return telemetry, None
        label = f"首字 {ttft_ms / 1000:.1f}s"
        if telemetry.startswith("🐾 "):
            return f"🐾 {label} · {telemetry[2:]}", ttft_ms
        if telemetry:
            return f"🐾 {label} · {telemetry}", ttft_ms
        return f"🐾 {label}", ttft_ms

    async def _with_worktree_receipt(self, task: TaskRecord, text: str) -> str:
        wt_manager = getattr(self._deps, "worktrees", None)
        if (
            wt_manager is None
            or str(task.specialist) != SpecialistId.CODER.value
        ):
            return text
        try:
            receipt = await wt_manager.receipt_for_session(task.session_id)
        except Exception:
            logger.debug("Worktree receipt lookup failed", exc_info=True)
            return text
        if not receipt or receipt in text:
            return text
        return f"{text}\n\n{receipt}" if text else receipt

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

    async def _deliver_output(
        self,
        task: TaskRecord,
        message: FinalMessage,
        *,
        text: str,
        alert_reason: str,
        orchestrated_child: bool,
        live_approval: ApprovalBrief | None = None,
    ) -> str:
        text = await self._with_worktree_receipt(task, text)
        if orchestrated_child:
            await self._emit_child_report(task, text)
            if task.report_status == ReportStatus.NEED_DECISION:
                await self._emit_final_event(
                    task,
                    message,
                    text=text,
                    alert_reason=alert_reason,
                    live_approval=live_approval,
                )
            return text
        handed_over = task.report_status in (
            ReportStatus.HANDOFF,
            ReportStatus.DISPATCHED,
        )
        if task.kind == TaskKind.CONSULT:
            await self._emit_child_report(task, text)
            return text
        if (
            task.specialist == SpecialistId.MAIN
            and task.report_status == ReportStatus.HANDOFF
            and task.handoff_target
        ):
            try:
                await self._send_external(
                    task,
                    f"↪ 转交 `{task.handoff_target}`：{text}",
                    alert_reason,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Handoff external delivery deferred for %s: %s",
                    task.task_id,
                    exc,
                )
        elif not handed_over:
            web_text = text
            external_ok = True
            try:
                await self._send_external(task, text, alert_reason)
            except Exception as exc:  # noqa: BLE001
                if (
                    task.reply_target is not None
                    and task.reply_target.kind == ReplyKind.POCKET_CALLBACK
                ):
                    raise
                external_ok = False
                logger.warning(
                    "External delivery deferred to outbox for %s: %s",
                    task.task_id,
                    exc,
                )
                if _is_watch_delivery(task):
                    web_text = f"{text}\n\n（飞书推送暂时失败，请在此查看）"
            await self._emit_final_event(
                task,
                message,
                text=web_text,
                alert_reason=alert_reason,
                live_approval=live_approval,
            )
            if external_ok and _is_feishu_target(task.reply_target):
                await self._deps.ledger.mark_thread_read_current(
                    task.thread_key
                )
            return web_text
        return text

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
        )

    async def deliver(self, message: FinalMessage) -> None:
        """Flush progress card, append receipts, send externally, and settle DB."""
        if self._bridge is not None:
            await self._bridge.flush()
        latest = await self._deps.ledger.get_task(self._task.task_id)
        if latest is None:
            raise LookupError(f"Task missing on delivery: {self._task.task_id}")
        if latest.final_message_id == message.final_message_id:
            return
        settled_owner = await self._deps.ledger.find_task_by_final_message(
            latest.session_id, message.final_message_id
        )
        if (
            settled_owner is not None
            and settled_owner.task_id != latest.task_id
        ):
            return
        if latest.stop_reason:
            await self._deps.ledger.supersede_outbox_for_task(latest.task_id)
            return
        if latest.status in TASK_TERMINAL_STATUSES:
            return
        self._final_message_id = message.final_message_id
        self._outbox_kind = (
            "need_decision"
            if latest.report_status == ReportStatus.NEED_DECISION
            else "final"
        )
        waiting_approval_json = ""
        live_approval: ApprovalBrief | None = None
        if latest.report_status == ReportStatus.NEED_DECISION:
            live_approval = await build_approval_brief(latest, self._deps.store)
            waiting_approval_json = (
                latest.waiting_approval_json
                or encode_waiting_approval(
                    live_approval, requested_at=utc_now()
                )
            )
        receipts = self._deps.runtime.get_wiki_receipts(latest.session_id)
        alert_reason = self._alert_reason(
            latest.session_id, latest.report_status
        )
        text = _append_missing_receipts(
            latest.summary or message.content, receipts
        )
        thread = await self._deps.ledger.get_thread(latest.thread_key)
        child = (
            latest.kind == TaskKind.DISPATCH
            and latest.specialist != SpecialistId.MAIN
            and (thread is None or thread.active_task_id != latest.task_id)
        )
        if not child and latest.kind != TaskKind.CONSULT:
            text = await self._publish_outbound(latest, text)
        text = await self._deliver_output(
            latest,
            message,
            text=text,
            alert_reason=alert_reason,
            orchestrated_child=child,
            live_approval=live_approval,
        )
        settled = await self._deps.ledger.settle_delivered(
            latest.task_id,
            message.final_message_id,
            text,
            policy=self._settle_policy(latest, orchestrated_child=child),
            waiting_approval_json=waiting_approval_json,
        )
        if settled.stop_reason or settled.status in (
            TaskStatus.FAILED,
            TaskStatus.INTERRUPTED,
        ):
            return
        self._deps.runtime.pop_wiki_receipts(latest.session_id)
        self._deps.runtime.pop_cloud_locked(latest.session_id)

    async def notify_native_approval(self, brief: ApprovalBrief) -> None:
        """Emit and send recovered native approval without settling."""
        self._outbox_kind = "need_decision"
        self._final_message_id = f"approval:{self._task.task_id}"
        redeliver_seq = (
            await self._deps.ledger.retire_failed_outbox_for_redelivery(
                self._task.task_id, kind="need_decision"
            )
        )
        if redeliver_seq:
            # Previous approval card hit terminal failed (e.g. transient outage
            # across retries); mint a fresh monotonic intent key so recovery
            # re-enqueues even after multiple consecutive delivery outages.
            self._final_message_id = (
                f"approval:{self._task.task_id}:redeliver:{redeliver_seq}"
            )
        text = f"{brief.render_markdown()}\n\n请选择批准或拒绝后继续。"
        if self._deps.event_bus is not None and not (
            await self._deps.ledger.has_output_event(
                self._task.task_id, "need_decision"
            )
        ):
            await self._deps.event_bus.emit(
                thread_key=self._task.thread_key,
                task_id=self._task.task_id,
                session_id=self._task.session_id,
                specialist=str(self._task.specialist),
                kind="need_decision",
                payload={
                    "text": text,
                    "final_message_id": "",
                    "alert_reason": "need_decision",
                    "approval_id": self._task.task_id,
                    "approval_brief": brief.as_payload(),
                },
            )
        if self._task.kind != TaskKind.CONSULT:
            await self._send_external(self._task, text, "need_decision")

    async def notify_failure(self, error: str) -> None:
        """Emit and deliver a terminal failure without settling the task."""
        from nika.error_view import humanize_error, is_cancellation

        if is_cancellation(error) or self._task.stop_reason:
            return
        if self._bridge is not None:
            try:
                await self._bridge.flush()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Flush before error notice failed: %s", exc)
        text, safe_detail = humanize_error(error)
        self._outbox_kind = "error"
        err_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
        self._final_message_id = f"error:{err_hash}"
        if self._deps.event_bus is not None and not (
            await self._deps.ledger.has_output_event(
                self._task.task_id, "error"
            )
        ):
            try:
                await self._deps.event_bus.emit(
                    thread_key=self._task.thread_key,
                    task_id=self._task.task_id,
                    session_id=self._task.session_id,
                    specialist=str(self._task.specialist),
                    kind="error",
                    payload={
                        "text": text,
                        "error": safe_detail,
                        "retryable": True,
                    },
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to emit task error event: %s", exc)
        if self._task.kind != TaskKind.CONSULT:
            await self._send_external(self._task, text, "failed", failure=True)
            if not self._offline and _is_feishu_target(self._task.reply_target):
                await self._deps.ledger.mark_thread_read_current(
                    self._task.thread_key
                )

    async def _resolve_card_decision(
        self, task: TaskRecord, *, failure: bool
    ) -> tuple[str, str, TaskRecord | None]:
        if failure:
            return CardState.ERROR, "", None
        if task.report_status == ReportStatus.NEED_DECISION:
            return CardState.NEED_DECISION, task.task_id, task
        pending = await self._deps.ledger.get_latest_need_decision_task(
            task.thread_key
        )
        if pending is not None:
            return CardState.NEED_DECISION, pending.task_id, pending
        return CardState.FINAL, "", None

    async def _approval_card_text(
        self, pending: TaskRecord, fallback: str
    ) -> str:
        brief = await build_approval_brief(pending, self._deps.store)
        body = (pending.summary or fallback).strip()
        header = ""
        if pending.task_id != self._task.task_id:
            who = specialist_label(str(pending.specialist))
            header = f"**[{who}] 请求拍板**\n\n"
        return f"{header}{brief.render_markdown()}\n\n{body}".strip()

    def _bridge_elapsed_ms(self) -> float | None:
        bridge = self._card_bridge()
        if bridge is None or not hasattr(bridge, "tracker"):
            return None
        tracker = bridge.tracker
        spent = tracker._clock() - tracker._started_at
        return max(0.0, spent * 1000)

    async def _card_footer(
        self, task: TaskRecord, body: str
    ) -> tuple[str, str]:
        lines = body.splitlines()
        receipts = [
            ln.strip() for ln in lines if ln.startswith(("📝 Wiki:", "📄 Doc:"))
        ]
        kept = [
            ln for ln in lines if not ln.startswith(("📝 Wiki:", "📄 Doc:"))
        ]
        telemetry = ""
        if not failure_or_pending(task):
            telemetry = await latest_turn_telemetry(
                self._deps.store,
                task.session_id,
                elapsed_ms=self._bridge_elapsed_ms(),
            )
        footer = "\n".join(
            p for p in [telemetry, *self._attachment_labels, *receipts] if p
        )
        return "\n".join(kept).strip(), footer

    async def _ensure_chunk_intents(
        self,
        task: TaskRecord,
        target: ReplyTarget,
        chunks: Sequence[str],
        msg_id: str,
        *,
        footer: str = "",
    ) -> list[OutboxRecord]:
        """Persist every chunk intent before the first network send."""
        return [
            await self._deps.ledger.ensure_outbox_intent(
                thread_key=task.thread_key,
                task_id=task.task_id,
                kind=self._outbox_kind,
                idempotency_key=f"feishu:{task.task_id}:{msg_id}:{idx}",
                reply_target=target,
                chunk_index=idx,
                text=chunk,
                footer=footer if idx == 0 else "",
            )
            for idx, chunk in enumerate(chunks)
        ]

    async def _send_via_outbox(
        self,
        task: TaskRecord,
        *,
        idempotency_key: str,
        target: ReplyTarget | None,
        chunk_index: int,
        text: str,
        alert_reason: str = "",
        send_fn: Callable[[str], Awaitable[str]],
        intent: OutboxRecord | None = None,
    ) -> str:
        """Persist outbound intent first, send once, and record transport id."""
        if target is None or target.kind == ReplyKind.WEB_ONLY:
            return ""
        rec = intent or await self._deps.ledger.ensure_outbox_intent(
            thread_key=task.thread_key,
            task_id=task.task_id,
            kind=self._outbox_kind,
            idempotency_key=idempotency_key,
            reply_target=target,
            chunk_index=chunk_index,
            text=text,
            alert_reason=alert_reason,
        )
        if rec.status in ("superseded", "failed"):
            return rec.external_id
        if rec.status in ("sent", "acked"):
            if (
                chunk_index == 0
                and rec.external_id
                and target.kind == ReplyKind.FEISHU_CARD
            ):
                await self._deps.ledger.set_live_card_id(
                    task.task_id, rec.external_id
                )
            return rec.external_id
        if self._offline:
            return ""
        claim = await self._deps.ledger.claim_outbox_intent(rec.outbox_id)
        if not claim:
            fresh = await self._deps.ledger.get_outbox_intent(
                rec.idempotency_key
            )
            if fresh is not None and fresh.status in (
                "sent",
                "acked",
                "superseded",
            ):
                if (
                    chunk_index == 0
                    and fresh.external_id
                    and target.kind == ReplyKind.FEISHU_CARD
                ):
                    await self._deps.ledger.set_live_card_id(
                        task.task_id, fresh.external_id
                    )
                return fresh.external_id
            return ""
        try:
            ext_id = await send_fn(rec.idempotency_key)
        except Exception as exc:
            failure = classify_outbox_failure(
                exc,
                attempts=rec.attempts + 1,
                remote_dedup=supports_remote_dedup(
                    self._deps.feishu_transport, target
                ),
            )
            await self._deps.ledger.mark_outbox_attempt_failed(
                rec.outbox_id,
                failure.detail,
                claim=claim,
                terminal=failure.terminal,
            )
            if self._deps.on_outbox_retry is not None:
                self._deps.on_outbox_retry()
            raise
        except BaseException:
            await asyncio.shield(
                self._deps.ledger.release_outbox_claim(
                    rec.outbox_id, claim=claim
                )
            )
            raise
        await self._deps.ledger.mark_outbox_sent(
            rec.outbox_id, external_id=ext_id or "", claim=claim
        )
        if chunk_index == 0 and ext_id and target.kind == ReplyKind.FEISHU_CARD:
            await self._deps.ledger.set_live_card_id(task.task_id, ext_id)
        return ext_id

    async def _send_card_dest(
        self,
        dest: str,
        chunk: str,
        task: TaskRecord,
        state: str,
        approval_id: str,
        footer: str,
        *,
        idempotency_key: str = "",
    ) -> str:
        tx = self._deps.feishu_transport
        meta = CardMeta(
            thread_key=task.thread_key,
            state=state,
            approval_id=approval_id,
            footer=footer,
        )
        if idempotency_key and isinstance(tx, IdempotentCardTransport):
            return await tx.send_card_idempotent(
                dest,
                chunk,
                idempotency_key=idempotency_key,
                meta=meta,
            )
        if isinstance(tx, ActionCardTransport):
            return await tx.send_action_card(dest, chunk, meta=meta)
        return await tx.send_card(dest, chunk)

    async def _patch_card_dest(
        self,
        card_id: str,
        chunk: str,
        task: TaskRecord,
        state: str,
        approval_id: str,
        footer: str,
    ) -> str:
        tx = self._deps.feishu_transport
        if isinstance(tx, ActionCardTransport):
            await tx.patch_action_card(
                card_id,
                chunk,
                meta=CardMeta(
                    thread_key=task.thread_key,
                    state=state,
                    approval_id=approval_id,
                    footer=footer,
                ),
            )
        else:
            await tx.patch_card(card_id, chunk)
        return card_id

    async def _deliver_via_bridge(
        self,
        bridge: Any,
        task: TaskRecord,
        target: ReplyTarget,
        chunks: Sequence[str],
        *,
        state: str,
        approval_id: str,
        footer: str,
    ) -> None:
        if not bridge.can_finalize():
            await bridge.card.emit_progress(f"✓ [{task.specialist}] {state}")
            return
        msg_id = self._final_message_id or "error"

        async def _finalize_first(_key: str) -> str:
            await bridge.card.finalize(
                chunks[0],
                state=state,
                approval_id=approval_id,
                footer=head_footer,
            )
            return str(bridge.card.card_id or "")

        intents = await self._ensure_chunk_intents(
            task, target, chunks, msg_id, footer=footer
        )
        head_footer = intents[0].footer or footer
        first_key = intents[0].idempotency_key
        if hasattr(bridge.card, "finalize_idempotency_key"):
            bridge.card.finalize_idempotency_key = first_key
        await self._send_via_outbox(
            task,
            idempotency_key=first_key,
            target=target,
            chunk_index=0,
            text=chunks[0],
            send_fn=_finalize_first,
            intent=intents[0],
        )
        dest = _reply_dest(target)
        for idx, extra in enumerate(chunks[1:], 1):

            async def _send_extra(key: str, chunk: str = extra) -> str:
                return await self._send_card_dest(
                    dest,
                    chunk,
                    task,
                    CardState.FINAL,
                    "",
                    "",
                    idempotency_key=key,
                )

            await self._send_via_outbox(
                task,
                idempotency_key=intents[idx].idempotency_key,
                target=target,
                chunk_index=idx,
                text=extra,
                send_fn=_send_extra,
                intent=intents[idx],
            )

    async def _send_chunked_cards(
        self,
        dest: str,
        chunks: Sequence[str],
        task: TaskRecord,
        target: ReplyTarget,
        *,
        state: str,
        approval_id: str,
        footer: str,
    ) -> None:
        msg_id = self._final_message_id or "error"
        intents = await self._ensure_chunk_intents(
            task, target, chunks, msg_id, footer=footer
        )
        head_footer = intents[0].footer or footer
        for idx, chunk in enumerate(chunks):
            first = idx == 0
            chunk_state = state if first else CardState.FINAL
            chunk_approval = approval_id if first else ""
            chunk_footer = head_footer if first else ""
            card_id = (task.live_card_id or "") if first else ""

            async def _send_one(
                key: str,
                *,
                chunk: str = chunk,
                c_state: str = chunk_state,
                c_approval: str = chunk_approval,
                c_footer: str = chunk_footer,
                patch_id: str = card_id,
            ) -> str:
                if patch_id:
                    return await self._patch_card_dest(
                        patch_id,
                        chunk,
                        task,
                        c_state,
                        c_approval,
                        c_footer,
                    )
                return await self._send_card_dest(
                    dest,
                    chunk,
                    task,
                    c_state,
                    c_approval,
                    c_footer,
                    idempotency_key=key,
                )

            await self._send_via_outbox(
                task,
                idempotency_key=intents[idx].idempotency_key,
                target=target,
                chunk_index=idx,
                text=chunk,
                send_fn=_send_one,
                intent=intents[idx],
            )

    async def _send_feishu_card(
        self,
        task: TaskRecord,
        target: ReplyTarget,
        text: str,
        *,
        failure: bool,
    ) -> None:
        from nika.im.feishu_markdown import chunk_feishu_text

        state, approval_id, pending = await self._resolve_card_decision(
            task, failure=failure
        )
        body_text = text
        if state == CardState.NEED_DECISION and pending is not None:
            body_text = await self._approval_card_text(pending, text)
        clean_body, footer = await self._card_footer(task, body_text)
        chunks = chunk_feishu_text(clean_body or "…", limit=2000)
        bridge = self._card_bridge()
        if (
            bridge is not None
            and not bridge.card.is_finalized
            and not bridge.card.degraded
        ):
            await self._deliver_via_bridge(
                bridge,
                task,
                target,
                chunks,
                state=state,
                approval_id=approval_id,
                footer=footer,
            )
            return
        await self._send_chunked_cards(
            _reply_dest(target),
            chunks,
            task,
            target,
            state=state,
            approval_id=approval_id,
            footer=footer,
        )

    async def _send_external(
        self,
        task: TaskRecord,
        text: str,
        alert_reason: str,
        *,
        failure: bool = False,
    ) -> None:
        current = await self._deps.ledger.get_task(task.task_id)
        if current is None or current.stop_reason:
            return
        if not failure and current.status in (
            TaskStatus.FAILED,
            TaskStatus.INTERRUPTED,
        ):
            return
        target = task.reply_target
        if target is None:
            return
        msg_id = self._final_message_id or "error"
        if target.kind == ReplyKind.FEISHU_CARD:
            await self._send_feishu_card(task, target, text, failure=failure)
        elif target.kind == ReplyKind.FEISHU_COMMENT:
            cid = str(target.metadata.get("comment_id", "")).strip()
            if not cid:
                raise ValueError(
                    f"Missing comment_id on FEISHU_COMMENT task {task.task_id}"
                )
            await self._send_via_outbox(
                task,
                idempotency_key=f"comment:{task.task_id}:{msg_id}",
                target=target,
                chunk_index=0,
                text=text,
                alert_reason=alert_reason,
                send_fn=lambda _key: self._deps.feishu_transport.reply_comment(
                    target.channel_id, cid, text
                ),
            )
        elif target.kind == ReplyKind.POCKET_CALLBACK:
            if self._deps.pocket_callback_sender is None:
                logger.warning(
                    "Skipping Pocket callback for %s: no sender configured",
                    task.task_id,
                )
                return

            async def _send_pocket(_key: str) -> str:
                assert self._deps.pocket_callback_sender is not None
                await self._deps.pocket_callback_sender(
                    PocketCallbackNotice(target, text, alert_reason)
                )
                return ""

            await self._send_via_outbox(
                task,
                idempotency_key=f"pocket:{task.task_id}:{msg_id}",
                target=target,
                chunk_index=0,
                text=text,
                alert_reason=alert_reason,
                send_fn=_send_pocket,
            )
