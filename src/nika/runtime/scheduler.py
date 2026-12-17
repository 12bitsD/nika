"""Task scheduler, message_peer tool, and crash recovery.

Spec / Ownership:
- Ingress chain: accept_ingress -> exhaustive match on IngressAction
  (DUPLICATE / STEER_ACTIVE / RESUME_DECISION / START_NEW).
- Execution chain: load pack -> scope tools & skills -> run nextloop.AgentLoop
  -> settle delivery -> spawn handoff.
- Recovery chain: online/offline share _recover(*, resume_queued) so RUNNING
  redelivery and QUEUED handling stay symmetric.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, assert_never, cast

from nextloop import (
    AgentLoop,
    Completed,
    CompositeToolRuntime,
    FinalMessage,
    LoopConfig,
    ModelProvider,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolRegistry,
    ToolRuntime,
    ToolSpec,
    TurnContext,
    TurnOutcome,
    TurnStatus,
    new_id,
    utc_now,
)
from nextloop.adapters.capabilities import read_last_seq
from nextloop.execute.result_read import with_result_reads

from nika.contracts import (
    MAX_ASYNC_WAKE_RETRIES,
    QUEUE_DELETED_MARKER,
    QUEUE_STEERED_MARKER,
    RESERVED_SLASH_NAMES,
    TASK_EXECUTABLE_STATUSES,
    ApprovalScope,
    ControlAction,
    ControlActionKind,
    IngestOutcome,
    IngressEnvelope,
    PeerMessageRequest,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    SessionIdentity,
    SpecialistId,
    StateSyncState,
    TaskKind,
    TaskStatus,
    parse_specialist,
    verify_nextloop_version,
)
from nika.contracts import ORCHESTRATION_TOOLS as ORCHESTRATION_TOOLS
from nika.core.context_meter import CONTEXT_METERS
from nika.core.progress import (
    PreviewProgressBridge,
    build_approval_brief,
    encode_waiting_approval,
    native_approval_expired_from_snapshot,
)
from nika.core.tool_provenance import TOOL_PROVENANCE
from nika.core.wish_mode import (
    WISH_SPECIALIST,
    WISH_USAGE_TEXT,
    ReadOnlyToolView,
    extract_wish_body,
    is_wish_mission_call,
    seed_wish_session,
    wish_mission_call_id,
)
from nika.error_view import redact_display_text
from nika.im.feishu import (
    ActionCardTransport,
    CardMeta,
    CardState,
    IdempotentCardTransport,
    LiveStatusCardSession,
    supports_remote_dedup,
)
from nika.im.pocket import PocketCallbackNotice
from nika.memory.memory_prefix import (
    FrozenPrefixAssembler,
    SoftAwareness,
    format_soft_awareness,
)
from nika.outbox_policy import classify_outbox_failure
from nika.skills.packs import SpecialistPack, is_hidden_specialist
from nika.skills.skill_admin import safe_skill_view
from nika.storage.ledger_records import (
    STOP_REASON_USER,
    ChildTaskSpec,
    IngressAction,
    OutboxRecord,
    SettlePolicy,
    TaskRecord,
    ThreadRecord,
    task_prompt_preview,
)
from nika.timing import observe, observe_ms
from nika.tool_compact import normalize_disclosure_mode
from nika.workspace.plan_mode import (
    PLAN_BLOCKED_TOOLS,
    invalidate_plan_cache,
    record_task_plan_taint,
)

from .btw_mode import BtwHandle as BtwHandle
from .btw_mode import BtwRunner
from .delivery import (
    RecoverySummary,
    TaskDeliveryOwner,
    _decision_validation_error,
    _reply_dest,
)
from .delivery import (
    SchedulerDeps as SchedulerDeps,
)
from .dispatch_view import (
    build_dispatch_board,
    dispatch_brief_from_request,
    dispatch_preview,
    format_cross_card_inflight,
)
from .events import UnifiedPreviewBridge
from .message_context import (
    USER_STEER_PREFIX,
    build_turn_envelope,
    sender_kind,
)
from .orchestration import (
    CONSULT_FORBIDDEN_TOOLS,
    register_specialist_orchestration,
    with_specialist_enum,
)
from .run_queue import RunQueue
from .team_ops import (
    TEAM_CTL_SPEC as TEAM_CTL_SPEC,
)
from .team_ops import (
    format_child_report_with_receipt,
    register_team_ops,
)

_COMPLETED_PREFIX_LIMIT = 256
_SYNC_DISPATCH_QUEUE_GRACE_S = 8.0
_SYNC_DISPATCH_TOTAL_BUDGET_S = 35.0

SKILL_VIEW_SPEC = ToolSpec(
    name="skill_view",
    description="加载指定操作说明书的完整内容",
    parameters={
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "required": ["name"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.PARALLEL,
    effect=ToolEffect.READ_ONLY,
)

MESSAGE_PEER_SPEC = ToolSpec(
    name="message_peer",
    description="给专职分身发消息协作",
    parameters={
        "type": "object",
        "properties": {
            "specialist": {
                "type": "string",
                "enum": ["coder", "doc_research", "eval", "top_talent"],
            },
            "message": {
                "type": "string",
                "description": (
                    "要跟分身说的任务目标或续聊补充（不含人设闲聊或密钥；"
                    "仅作废旧单时可省略）"
                ),
            },
            "files": {
                "type": "array",
                "items": {"type": "string"},
                "description": "已定位的关键文件路径或行号列表（可选）",
            },
            "constraints": {
                "type": "string",
                "description": "硬禁止项与必须守住的边界（可选）",
            },
            "acceptance": {
                "type": "string",
                "description": "验收标准与必报实证（可选）",
            },
            "wait": {
                "type": "boolean",
                "description": (
                    "false（默认）异步入队立即返回 task_id；true 同步等待"
                    "（超时或忙时自动降级为异步）"
                ),
            },
            "cancel_task_id": {
                "type": "string",
                "description": "作废本卡某个仍在排队未执行的旧任务 task_id（可选）",
            },
            "clear_context": {
                "type": "boolean",
                "description": (
                    "派单前原地清空该分身历史上下文（仅目标分身空闲时生效；"
                    "若分身忙或清空失败则直接报错、不派发任务，适合抛开旧历史做独立 Review）"
                ),
            },
        },
        "required": ["specialist"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.PARALLEL,
    effect=ToolEffect.NON_IDEMPOTENT,
)

logger = logging.getLogger(__name__)


def _lookup_pack(
    packs: Mapping[Any, SpecialistPack],
    specialist: SpecialistId | str,
) -> SpecialistPack | None:
    by_str: Mapping[Any, SpecialistPack] = packs
    found = by_str.get(specialist)
    return found if found is not None else by_str.get(str(specialist))


_SKILL_SLASH_RE = re.compile(r"^/([a-z0-9][a-z0-9_-]{0,62})(?:\s([\s\S]*))?$")
_SKILL_EMPTY_ARGS = (
    "（未提供额外参数，请按技能默认流程处理，缺少必要信息时先向用户确认。）"
)


_MENTION_FILE_RE = re.compile(r"@\[file:([^\]\r\n]{1,240})\]")
_MENTION_THREAD_RE = re.compile(
    r"@\[thread:([^\]|\r\n]{1,160})\|([^\]\r\n]{1,120})\]"
)


def _clean_mention_text(raw: str, limit: int) -> str:
    cleaned = "".join(ch for ch in raw if ch >= " " and ch != "\x7f")
    return cleaned.replace("<", "&lt;").replace(">", "&gt;")[:limit]


def _expand_mention_prompt(text: str) -> str:
    """Explain @[file:...] / @[thread:...] tokens at the model boundary only."""
    files = list(dict.fromkeys(_MENTION_FILE_RE.findall(text)))[:20]
    threads = list(dict.fromkeys(_MENTION_THREAD_RE.findall(text)))[:10]
    if not files and not threads:
        return text
    lines = [
        "[Context mentions]",
        "用户通过 @ 引用了以下上下文（正文中的 @[...] 为引用标记，不是文件内容）：",
    ]
    if files:
        lines.append(
            "- 工作区文件（路径相对于当前线程工作区，请按需用 read / grep 查看）："
        )
        lines.extend(f"  - {_clean_mention_text(f, 200)}" for f in files)
    if threads:
        lines.append(
            "- 历史会话（可用 session_ctl(action='find'|'inspect') 或 search_trace 检索）："
        )
        lines.extend(
            "  - " + _clean_mention_text(title.strip(), 80)
            for _, title in threads
        )
    return "\n".join(lines) + "\n\n" + text


def _expand_skill_slash_prompt(text: str, pack: SpecialistPack | None) -> str:
    """Expand ``/<active_skill> <args>`` at the model input boundary only."""
    if pack is None or pack.skill_registry is None:
        return text
    match = _SKILL_SLASH_RE.match(text.strip())
    if match is None:
        return text
    name = match.group(1)
    if name in RESERVED_SLASH_NAMES:
        return text
    if not any(s.name == name for s in pack.skill_registry.list()):
        return text
    arg = match.group(2) or ""
    if not arg.strip():
        arg = _SKILL_EMPTY_ARGS
    else:
        arg = re.sub(r"</user_request", "&lt;/user_request", arg, flags=re.I)
    return (
        f"[Skill: {name}]\n"
        f"用户通过 `/{name}` 显式调用技能。请先调用 "
        f'`skill_view(name="{name}")` 读取技能说明，并遵循该技能的流程处理下方 '
        "`<user_request>` 中的用户请求"
        "（若当前处于只读/计划模式，仍只读规划，不执行写操作）。\n\n"
        f"<user_request>\n{arg}\n</user_request>"
    )


def _with_provider_context_window(
    loop_cfg: LoopConfig, provider: ModelProvider
) -> LoopConfig:
    describe = getattr(provider, "describe_models", None)
    if not callable(describe):
        return replace(loop_cfg, max_steps=None)
    info = describe()
    raw_window = (
        info.get("context_window") if isinstance(info, Mapping) else None
    )
    if (
        not isinstance(raw_window, int)
        or isinstance(raw_window, bool)
        or raw_window <= 0
    ):
        return replace(loop_cfg, max_steps=None)
    reserve = min(loop_cfg.output_reserve, max(0, raw_window // 4))
    return replace(
        loop_cfg,
        context_window=raw_window,
        output_reserve=reserve,
        max_steps=None,
    )


def _runtime_overhead_bytes(loop_cfg: LoopConfig, tools: ToolRuntime) -> int:
    size = len(loop_cfg.system_prompt.encode("utf-8"))
    size += sum(
        96 + len(m.content.encode("utf-8")) for m in loop_cfg.bootstrap_messages
    )
    for spec in tools.catalog():
        desc = spec.description or ""
        size += 96 + len(spec.name.encode("utf-8")) + len(desc.encode("utf-8"))
        size += len(
            json.dumps(spec.parameters, ensure_ascii=False).encode("utf-8")
        )
    return size


def peer_specialist_names(
    packs: Mapping[Any, SpecialistPack],
) -> list[str]:
    """Return sorted visible non-main specialist names for peer tool schemas."""
    return sorted(
        {
            str(p.specialist)
            for p in packs.values()
            if not p.hidden and str(p.specialist) != SpecialistId.MAIN.value
        }
    )


def _message_peer_spec(specialists: Sequence[str]) -> ToolSpec:
    fallback = ["coder", "doc_research", "eval", "top_talent"]
    return with_specialist_enum(
        MESSAGE_PEER_SPEC, list(specialists) or fallback
    )


def _parse_peer_message_request(args: Mapping[str, Any]) -> PeerMessageRequest:
    raw_spec = str(args["specialist"]).strip()
    if raw_spec in (SpecialistId.MAIN.value, WISH_SPECIALIST):
        raise ValueError(f"Cannot message '{raw_spec}' via message_peer")
    raw_files = args.get("files") or ()
    files = (
        tuple(str(item) for item in raw_files)
        if isinstance(raw_files, (list, tuple))
        else ()
    )
    raw_wait = args.get("wait", False)
    raw_clear = args.get("clear_context", False)
    return PeerMessageRequest(
        specialist=parse_specialist(str(args["specialist"]).strip()),
        message=str(args.get("message") or ""),
        files=files,
        constraints=str(args.get("constraints") or ""),
        acceptance=str(args.get("acceptance") or ""),
        wait=raw_wait if isinstance(raw_wait, bool) else False,
        cancel_task_id=str(args.get("cancel_task_id") or ""),
        clear_context=raw_clear if isinstance(raw_clear, bool) else False,
    )


@dataclass(frozen=True)
class DecisionContext:
    """Validated owner-decision context for one pending approval task."""

    task: TaskRecord
    action: ControlAction
    note: str

    @property
    def approval_id(self) -> str:
        if self.action.approval_id in ("", "default"):
            return self.task.task_id
        return self.action.approval_id


_ACTIVE_TURN_ERROR = "Cannot recover a Session with an active Turn"


def _is_active_turn_error(exc: BaseException) -> bool:
    """True when nextloop refused recover() because a turn is still active."""
    return isinstance(exc, RuntimeError) and _ACTIVE_TURN_ERROR in str(exc)


class _NoopDeliveryOwner:
    """Fallback owner for closing orphaned turns whose task row is gone."""

    async def deliver(self, message: FinalMessage) -> None:
        return None


class NikaScheduler:
    """Async coordinator owning ingress routing, turn execution, and recovery."""

    def __init__(self, deps: SchedulerDeps) -> None:
        self._closing = False
        self._recovery_task_ids: set[str] = set()
        # Sessions whose orphaned-turn repair was skipped because a live turn
        # already owns them; retried on the next recovery sweep.
        self._active_turn_skips: set[str] = set()
        verify_nextloop_version()
        self._deps = deps
        self._loop = AgentLoop()
        self._btw_runner = BtwRunner(
            store=deps.store,
            ledger=deps.ledger,
            runtime=deps.runtime,
            provider_resolver=self._resolve_btw_provider,
        )
        self.watch_runner: Any | None = None
        self._closing = False
        self._runs = RunQueue(
            deps.ledger,
            self._loop,
            self._run_task,
            journal=deps.runtime.write_journal,
            on_task_failed=self._schedule_wake_retry_or_report,
        )
        self._bridges: dict[
            str, PreviewProgressBridge | UnifiedPreviewBridge
        ] = {}
        self._card_sessions: dict[str, tuple[str, LiveStatusCardSession]] = {}
        self._prefixes = FrozenPrefixAssembler(deps.memory_dir)
        self._task_memory = deps.task_memory
        self._live_prefix_sessions: set[str] = set()
        self._wish_provider: ModelProvider | None = None
        self._wish_provider_base: ModelProvider | None = None
        self._turn_model_overrides: OrderedDict[str, str] = OrderedDict()
        self._wish_close_tasks: set[asyncio.Task[None]] = set()
        self._completed_prefix_sessions: deque[str] = deque()
        self._control_locks: dict[str, asyncio.Lock] = {}
        self._active_dispatches: dict[str, set[str]] = {}
        self._async_watchers: set[str] = set()
        self._search_index_task: asyncio.Task[None] | None = None
        self._outbox_retry_task: asyncio.Task[None] | None = None
        self._outbox_drain_lock = asyncio.Lock()
        self._outbox_retry_initial_delay: float = 5.0
        self._wake_retry_task: asyncio.Task[None] | None = None
        self._wake_retry_initial_delay: float = 1.0
        if self._deps.on_outbox_retry is None:
            self._deps.on_outbox_retry = self._kick_outbox_retry
        self._register_orchestration_tools()

    def _kick_search_index(self) -> None:
        if self._closing:
            return
        existing = self._search_index_task
        if existing is not None and not existing.done():
            return
        self._search_index_task = asyncio.create_task(self._index_recent_turn())

    async def _index_recent_turn(self) -> None:
        try:
            for _ in range(4):
                n = await self._deps.ledger.index_search_backlog(max_rows=150)
                if n < 150:
                    break
                await asyncio.sleep(0)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Turn-end search indexing failed: %s", exc)

    def _kick_outbox_retry(self) -> None:
        if self._closing:
            return
        existing = self._outbox_retry_task
        if existing is not None and not existing.done():
            return
        self._outbox_retry_task = asyncio.create_task(self._outbox_retry_loop())

    def _kick_wake_retry(self) -> None:
        """Start the singleton in-process async-wake backoff rescanner."""
        if self._closing:
            return
        existing = self._wake_retry_task
        if existing is not None and not existing.done():
            return
        self._wake_retry_task = asyncio.create_task(self._wake_retry_loop())

    async def _wake_retry_loop(self) -> None:
        """Backoff-rescan unwoken async replies without a daemon restart."""
        delay = self._wake_retry_initial_delay
        has_pending = True
        while has_pending:
            await asyncio.sleep(delay)
            try:
                await self._recover_unwoken_async_replies()
                rows = await self._deps.ledger.list_unwoken_detached_children(
                    limit=1
                )
                has_pending = bool(rows)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("Async wake retry tick failed: %s", exc)
            delay = min(max(delay * 2, 0.05), 30.0)

    async def _outbox_retry_loop(self) -> None:
        """Backoff-drain deferred outbound rows until empty, then exit."""
        delay = self._outbox_retry_initial_delay
        pending: tuple[OutboxRecord | None, ...] = (None,)
        while True:
            await asyncio.sleep(delay)
            try:
                await self._drain_pending_outbox()
                pending = await self._deps.ledger.list_pending_outbox(limit=1)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("Outbox retry tick failed: %s", exc)
                pending = (None,)
            if not pending:
                return
            delay = min(max(delay * 2, 0.05), 120.0)

    @property
    def active_tasks(self) -> tuple[asyncio.Task[None], ...]:
        return self._runs.active_tasks

    def release_session_caches(self, session_ids: Sequence[str]) -> None:
        """Evict cached prefixes, context meters, and tool state after rewind."""
        for sid in dict.fromkeys(session_ids):
            self._release_prefix(sid)

    def _release_prefix(self, session_id: str) -> None:
        TOOL_PROVENANCE.evict(session_id)
        CONTEXT_METERS.evict(session_id)
        self._prefixes.release(session_id)
        self._deps.runtime.release_session_state(session_id)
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
            if oldest not in self._live_prefix_sessions:
                self._prefixes.release(oldest)

    def _retire_wish_provider(self) -> None:
        old = self._wish_provider
        base = self._wish_provider_base
        self._wish_provider = None
        self._wish_provider_base = None
        if old is None or old is base:
            return
        close_fn = getattr(old, "close_overlays", None)
        if not callable(close_fn):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(close_fn())
        self._wish_close_tasks.add(task)
        task.add_done_callback(self._wish_close_tasks.discard)

    def set_provider(self, provider: ModelProvider) -> None:
        """Swap the ModelProvider used by subsequent turns (tests/hot-swap)."""
        self._retire_wish_provider()
        self._deps.provider = provider

    def set_provider_resolver(
        self, resolver: Callable[[str], ModelProvider] | None
    ) -> None:
        """Swap specialist-aware routing used by subsequent turns."""
        self._retire_wish_provider()
        self._deps.provider_resolver = resolver

    def set_tool_disclosure(self, mode: str | bool) -> None:
        """Update disclosure mode for new sessions on config reload."""
        self._deps.tool_disclosure = normalize_disclosure_mode(mode)

    def _register_orchestration_tools(self) -> None:
        existing = {spec.name for spec in self._deps.runtime.catalog()}
        peers = peer_specialist_names(self._deps.packs)
        if "message_peer" not in existing:
            self._deps.runtime.register(
                _message_peer_spec(peers),
                self._handle_message_peer_tool,
                roles=["main"],
            )
        register_specialist_orchestration(
            self._deps.runtime,
            self._deps.ledger,
            self._deps.packs,
            self._run_consult_child,
            specialists=peers,
        )
        register_team_ops(
            self._deps.runtime,
            self._deps.ledger,
            self._deps.store,
            specialists=peers,
            scheduler=self,
        )

    async def _run_consult_child(self, child: TaskRecord) -> str | None:
        """Run an isolated depth=1 consult child synchronously for its parent."""
        try:
            await self._emit_task_started(child)
            await self._run_task(child, child.task_id)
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

    async def _spawn_handoff_target(self, settled: TaskRecord) -> None:
        """Start the queued handoff child created atomically on settle."""
        if (
            settled.status != TaskStatus.DONE
            or settled.kind == TaskKind.CONSULT
            or settled.report_status != ReportStatus.HANDOFF
            or (
                settled.specialist == SpecialistId.MAIN
                and not settled.handoff_target
            )
        ):
            return
        rerouted = await self._deps.ledger.get_handoff_child(settled.task_id)
        if rerouted is not None and rerouted.status == TaskStatus.QUEUED:
            self._transfer_live_card(settled.thread_key, rerouted.task_id)
            await self._emit_focus_switch(
                settled.thread_key,
                rerouted,
                specialist=str(rerouted.specialist),
                source="handoff",
                from_specialist=str(settled.specialist),
            )
            self._spawn_runner(rerouted)

    def _transfer_live_card(self, thread_key: str, task_id: str) -> None:
        entry = self._card_sessions.get(thread_key)
        if entry is not None and not entry[1].is_finalized:
            self._card_sessions[thread_key] = (task_id, entry[1])

    def _owns_card(self, task: TaskRecord) -> bool:
        entry = self._card_sessions.get(task.thread_key)
        return entry is None or entry[0] == task.task_id

    async def _emit_focus_switch(
        self,
        thread_key: str,
        task: TaskRecord,
        *,
        specialist: str,
        source: str,
        from_specialist: str = "",
    ) -> None:
        await self._deps.ledger.set_focus_specialist(thread_key, specialist)
        detail: dict[str, Any] = {"specialist": specialist}
        if from_specialist:
            detail["from_specialist"] = from_specialist
        await self._emit_state_sync(
            thread_key=thread_key,
            task=task,
            state=StateSyncState.SWITCHED,
            source=source,
            detail=detail,
        )

    async def _queue_position(self, task: TaskRecord) -> int:
        if task.kind == TaskKind.CONSULT:
            return 1
        rows = await self._deps.ledger.list_session_queue(
            task.session_id, limit=64
        )
        for idx, row in enumerate(rows, start=1):
            if row.task_id == task.task_id:
                return idx
        return len(rows) + 1

    async def _emit_queued_if_waiting(
        self, task: TaskRecord, *, source: str
    ) -> int:
        position = await self._queue_position(task)
        if position > 1:
            await self._emit_state_sync(
                thread_key=task.thread_key,
                task=task,
                state=StateSyncState.QUEUED,
                source=source,
                detail={
                    "specialist": str(task.specialist),
                    "queue_position": position,
                },
            )
        return position

    async def _restore_focus_after_dispatch(
        self,
        parent: TaskRecord,
        spec_id: SpecialistId | str,
        *,
        settled: TaskRecord | None,
    ) -> None:
        active = self._active_dispatches.get(parent.thread_key)
        if active is not None:
            active.discard(str(spec_id))
            if not active:
                self._active_dispatches.pop(parent.thread_key, None)
        if settled is not None and settled.report_status == (
            ReportStatus.NEED_DECISION
        ):
            return
        next_focus = next(iter(active)) if active else "main"
        restored = await self._deps.ledger.compare_and_set_focus_specialist(
            parent.thread_key, str(spec_id), next_focus
        )
        if restored:
            await self._emit_state_sync(
                thread_key=parent.thread_key,
                task=parent,
                state=StateSyncState.SWITCHED,
                source="dispatch_done",
                detail={"specialist": next_focus},
            )

    async def _detach_queued_dispatch(
        self,
        parent: TaskRecord,
        child: TaskRecord,
        *,
        position: int,
        reason: str,
        overlap_notice: str = "",
    ) -> Completed:
        """Register async watcher, emit queued(mode=async), return ticket."""
        self._track_async_watcher(parent, child)
        spec = str(child.specialist)
        is_running = child.status == TaskStatus.RUNNING
        await self._emit_state_sync(
            thread_key=parent.thread_key,
            task=child,
            state=(
                StateSyncState.RUNNING if is_running else StateSyncState.QUEUED
            ),
            source="dispatch_async",
            detail={
                "specialist": spec,
                "queue_position": 0 if is_running else position,
                "mode": "async",
                "reason": reason,
            },
        )
        stage = "running_async" if is_running else "queued_async"
        how = (
            "本派单已超过同步等待预算，自动转为后台异步执行"
            if is_running
            else f"本派单已自动转为后台异步排队（本卡会话排位 #{position}）"
        )
        return Completed(
            f"[execution_receipt: task_id={child.task_id} | specialist={spec} "
            f"| status={stage} "
            f"| queue_position={0 if is_running else position} "
            f"| async_wait=true | async_fallback=true]\n"
            f"分身 {spec} 当前在忙或受同卡审批/异步回包门禁约束（{reason}），"
            f"{how}，"
            f"完成后会通过 peer_reply_{child.task_id} 自动唤醒你（同 wait=False）。\n"
            "请勿空转轮询或重复派单；可先继续本卡其他工作，若本棒仅等此结果，"
            "先向牢大简报排队进度后正常结束本轮（/wish 下勿调 report_task done）。"
            f"{overlap_notice}"
        )

    async def _execute_peer_message_child(
        self,
        parent: TaskRecord,
        req: PeerMessageRequest,
        *,
        call_key: str,
        precreated_child: TaskRecord | None = None,
    ) -> Completed:
        spec_id = req.specialist
        active_queue = await self._deps.ledger.list_specialist_queue(
            str(spec_id), limit=6
        )
        overlap_notice = format_cross_card_inflight(
            active_queue,
            specialist=str(spec_id),
            thread_key=parent.thread_key,
        )
        session_busy = await self._session_busy(parent.thread_key, str(spec_id))
        detach_reason = ""
        if req.wait:
            gate = await self._deps.ledger.get_dispatch_detach_gate(
                parent.thread_key,
                str(spec_id),
                exclude_task_id=parent.task_id,
            )
            if gate.nd_gate:
                detach_reason = "approval_gate"
            elif gate.open_detached_sibling:
                detach_reason = "detached_sibling"
        detached_upfront = bool(detach_reason)
        if precreated_child is not None:
            child = precreated_child
            if detached_upfront and not child.async_wait:
                await self._deps.ledger.promote_dispatch_async(child.task_id)
        else:
            child = await self._deps.ledger.create_card_agent_task(
                ChildTaskSpec(
                    parent_task_id=parent.task_id,
                    origin_event_id=parent.origin_event_id or parent.task_id,
                    origin_call_id=call_key,
                    thread_key=parent.thread_key,
                    kind=TaskKind.DISPATCH,
                    specialist=spec_id,
                    depth=0,
                    prompt=req.render_prompt(),
                    reply_target=None,
                    async_wait=not req.wait or detached_upfront,
                )
            )
        handed_to_runner = False
        try:
            rendered = req.render_prompt()
            mode = "async" if (not req.wait or detached_upfront) else "sync"
            await self._emit_task_started(
                child,
                dispatch=dispatch_preview(
                    req,
                    mode=mode,
                    truncated=len(rendered) > 800,
                ),
                dispatch_full=dispatch_brief_from_request(req, mode=mode),
            )
            position = await self._emit_queued_if_waiting(child, source="dispatch")
            await self._emit_dispatch_boards_for_specialist(
                str(spec_id), extra_thread=parent.thread_key
            )
            self._active_dispatches.setdefault(parent.thread_key, set()).add(
                str(spec_id)
            )
            await self._emit_focus_switch(
                parent.thread_key, child, specialist=str(spec_id), source="dispatch"
            )
            if self._closing:
                return Completed(
                    f"[queued task_id={child.task_id} | specialist={str(spec_id)} "
                    f"| queue_position={position}]\n"
                    "进程正在关闭，任务保持排队；重启后由恢复逻辑按父任务状态接管。"
                )
            self._runs.ensure_task(child)
            handed_to_runner = True
        except BaseException:
            if not handed_to_runner:
                # precreated_child was committed during clear_resident_session;
                # never leave it stranded QUEUED if main is cancelled/errors out
                # before RunQueue takes ownership.
                await asyncio.shield(
                    self._deps.ledger.cancel_dispatch_tree(
                        child.task_id, thread_key=parent.thread_key
                    )
                )
            raise
        if not req.wait:
            self._track_async_watcher(parent, child)
            return Completed(
                f"[queued task_id={child.task_id} | specialist={str(spec_id)} "
                f"| queue_position={position}]\n"
                f"已加入 {str(spec_id)} 的消息队列（第 {position} 位）；"
                "完成后会自动把结果送回给你，请先继续处理其他事或直接回复牢大进展。"
                f"{overlap_notice}"
            )
        if detached_upfront:
            return await self._detach_queued_dispatch(
                parent,
                child,
                position=position,
                reason=detach_reason,
                overlap_notice=overlap_notice,
            )
        settled: TaskRecord | None = None
        detached = False
        waiter = asyncio.create_task(self._runs.wait_settled(child.task_id))
        try:
            done, _ = await asyncio.wait(
                {waiter}, timeout=_SYNC_DISPATCH_QUEUE_GRACE_S
            )
            if waiter in done:
                settled = waiter.result()
            else:
                fresh = await self._deps.ledger.get_task(child.task_id)
                promoted = False
                if fresh is not None and fresh.status == TaskStatus.QUEUED:
                    promoted = await self._deps.ledger.promote_dispatch_async(
                        child.task_id
                    )
                if promoted:
                    detached = True
                    current = await self._deps.ledger.get_task(child.task_id)
                    reason = (
                        "session_busy"
                        if session_busy or position > 1
                        else "grace_timeout"
                    )
                    current_pos = await self._queue_position(child)
                    if current_pos > 0:
                        position = current_pos
                    return await self._detach_queued_dispatch(
                        parent,
                        current or replace(child, async_wait=True),
                        position=position,
                        reason=reason,
                        overlap_notice=overlap_notice,
                    )
                # Child started running inside grace; bound synchronous wait
                # by a total budget so long TTFT also detaches asynchronously.
                remain = max(
                    0.0,
                    _SYNC_DISPATCH_TOTAL_BUDGET_S
                    - _SYNC_DISPATCH_QUEUE_GRACE_S,
                )
                done2, _ = await asyncio.wait({waiter}, timeout=remain)
                if waiter in done2:
                    settled = waiter.result()
                else:
                    promoted = await self._deps.ledger.promote_dispatch_async(
                        child.task_id
                    )
                    if promoted:
                        detached = True
                        current = await self._deps.ledger.get_task(
                            child.task_id
                        )
                        return await self._detach_queued_dispatch(
                            parent,
                            current or replace(child, async_wait=True),
                            position=0,
                            reason="running_budget_timeout",
                            overlap_notice=overlap_notice,
                        )
                    settled = await waiter
        finally:
            if not waiter.done():
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)
            if not detached:
                await self._restore_focus_after_dispatch(
                    parent, spec_id, settled=settled
                )
        report = await format_child_report_with_receipt(
            self._deps.store, spec_id, settled
        )
        if overlap_notice:
            return Completed(f"{report.content}{overlap_notice}")
        return report

    def _track_async_watcher(
        self, parent: TaskRecord, child: TaskRecord
    ) -> None:
        if self._closing or child.task_id in self._async_watchers:
            return
        self._async_watchers.add(child.task_id)
        watcher = asyncio.create_task(self._watch_async_child(parent, child))
        self._runs.track(watcher)

    async def _watch_async_child(
        self, parent: TaskRecord, child: TaskRecord
    ) -> None:
        try:
            settled = await self._runs.wait_settled(child.task_id)
            spec_id = parse_specialist(str(child.specialist))
            if settled is None or settled.stop_reason:
                return
            if not settled.async_wait and settled.status in (
                TaskStatus.FAILED,
                TaskStatus.INTERRUPTED,
            ):
                await self._restore_focus_after_dispatch(
                    parent, spec_id, settled=settled
                )
                return
            fresh_parent = await self._deps.ledger.get_task(parent.task_id)
            if (
                fresh_parent is None
                or fresh_parent.stop_reason
                or fresh_parent.status == TaskStatus.FAILED
            ):
                return
            if settled.status in (TaskStatus.FAILED, TaskStatus.INTERRUPTED):
                prompt = (
                    f"[异步回包 | peer_reply_{child.task_id}]\n"
                    f"你之前通过 message_peer 发给 {str(spec_id)} "
                    f"的异步子任务（task_id={child.task_id}）"
                    f"因进程重启或执行异常中断（状态：{settled.status.value}），"
                    "未产出最终结果。请按需重发该子任务，"
                    "或直接向牢大说明当前进度与受阻原因。"
                )
            else:
                await self._restore_focus_after_dispatch(
                    parent, spec_id, settled=settled
                )
                report = await format_child_report_with_receipt(
                    self._deps.store, spec_id, settled
                )
                prompt = (
                    f"[异步回包 | peer_reply_{child.task_id}]\n"
                    f"你之前通过 message_peer 发给 {str(spec_id)} 的异步排队任务"
                    f"（task_id={child.task_id}，含 wait=False 或忙时自动降级）"
                    f"已完成：\n"
                    f"{report.content}\n"
                    "请验收后直接向牢大交付/汇总，或推进下一棒。"
                )
            await self._deliver_async_reply(parent, child, prompt)
        finally:
            self._async_watchers.discard(child.task_id)

    async def _deliver_async_reply(
        self, parent: TaskRecord, child: TaskRecord, prompt: str
    ) -> None:
        reply_id = f"peer_reply_{child.task_id}"
        fresh_parent, fresh_child = await asyncio.gather(
            self._deps.ledger.get_task(parent.task_id),
            self._deps.ledger.get_task(child.task_id),
        )
        if (
            fresh_parent is None
            or fresh_parent.stop_reason
            or fresh_parent.status == TaskStatus.FAILED
            or (fresh_child is not None and fresh_child.stop_reason)
        ):
            await self._deps.ledger.mark_async_reply_delivered(child.task_id)
            return
        main_agent = await self._deps.ledger.get_latest_card_agent(
            parent.thread_key, SpecialistId.MAIN.value
        )
        if main_agent is not None and main_agent.stop_reason:
            await self._deps.ledger.mark_async_reply_delivered(child.task_id)
            return
        existing_wake = await self._deps.ledger.get_child_by_call_id(
            child.task_id, reply_id
        )
        requeue_wake = (
            existing_wake is not None
            and not existing_wake.stop_reason
            and existing_wake.status
            in (TaskStatus.INTERRUPTED, TaskStatus.FAILED)
        )
        if not requeue_wake:
            candidate_sids = {fresh_parent.session_id}
            if main_agent is not None:
                candidate_sids.add(main_agent.session_id)
            for sid in candidate_sids:
                if await self._deps.ledger.has_accepted_input(sid, reply_id):
                    await self._deps.ledger.mark_async_reply_delivered(
                        child.task_id
                    )
                    return
        if main_agent is not None and not requeue_wake:
            active = await self._deps.ledger.get_active_session_task(
                main_agent.session_id
            )
            if (
                active is not None
                and not active.stop_reason
                and active.status == TaskStatus.RUNNING
            ):
                claimed = await self._deps.ledger.claim_async_reply_delivery(
                    child.task_id
                )
                if not claimed:
                    return
                delivered = False
                try:
                    steered = await self._loop.steer(
                        main_agent.session_id, prompt, input_id=reply_id
                    )
                    if steered:
                        await asyncio.shield(
                            self._deps.ledger.mark_async_reply_delivered(
                                child.task_id
                            )
                        )
                        delivered = True
                        return
                finally:
                    if not delivered:
                        await asyncio.shield(
                            self._deps.ledger.release_async_reply_claim(
                                child.task_id
                            )
                        )
        wake = await self._deps.ledger.create_async_reply_wake(
            ChildTaskSpec(
                parent_task_id=child.task_id,
                origin_event_id=parent.origin_event_id or parent.task_id,
                origin_call_id=reply_id,
                thread_key=parent.thread_key,
                kind=TaskKind.DISPATCH,
                specialist=SpecialistId.MAIN,
                depth=0,
                prompt=prompt,
                reply_target=(
                    parent.reply_target
                    or await self._deps.ledger.get_thread_reply_target(
                        parent.thread_key
                    )
                ),
            )
        )
        if wake is None:
            return
        await self._emit_task_started(wake)
        self._runs.ensure_task(wake)

    async def _cancel_peer_task(
        self, thread_key: str, cancel_task_id: str
    ) -> str:
        if not cancel_task_id:
            return ""
        prior, tree = await self._deps.ledger.cancel_dispatch_tree(
            cancel_task_id, thread_key=thread_key
        )
        was_running = any(t.status == TaskStatus.RUNNING for t in tree)
        for cancelled in tree:
            if cancelled.granted_approval_scope:
                self._deps.runtime.revoke_task_grant(
                    cancelled.session_id, cancelled.granted_approval_scope
                )
            await self._runs.cancel_task(
                cancelled.task_id, session_id=cancelled.session_id
            )
        if prior is not None and was_running:
            self._runs._superseded.add(prior.task_id)
        self._runs.wake_all()
        if prior is not None:
            await self._emit_dispatch_boards_for_specialist(
                str(prior.specialist), extra_thread=prior.thread_key
            )
        restore_note = (
            " | running_writes=restore_on_exit" if was_running else ""
        )
        return (
            f"[cancelled task_id={cancel_task_id} | ok={prior is not None}"
            f"{restore_note}]\n"
        )

    async def _handle_message_peer_tool(
        self, args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        if self._closing:
            # nextloop shields tool cleanup past the turn cancellation, so this
            # handler can resume *after* close(); queueing a child now would
            # spawn a runner against a closed store.
            return Completed(
                "进程正在关闭，本次 message_peer 未派发；重启后请重发。",
                is_error=True,
            )
        identity = self._deps.runtime.get_identity(ctx.session_id)
        if identity is None or identity.specialist != SpecialistId.MAIN:
            raise ValueError("Only 'main' may call message_peer")
        req = _parse_peer_message_request(args)
        if is_hidden_specialist(self._deps.packs, str(req.specialist)):
            raise ValueError(
                f"Specialist '{str(req.specialist)}' is hidden and cannot "
                "receive message_peer"
            )
        if req.specialist not in self._deps.packs and len(self._deps.packs) > 1:
            raise ValueError(
                f"Specialist '{str(req.specialist)}' is not configured"
            )
        parent = await self._deps.ledger.get_task(identity.task_id)
        if parent is None:
            raise LookupError("Parent task not found")
        cancel_note = await self._cancel_peer_task(
            parent.thread_key, req.cancel_task_id
        )
        clear_note = ""
        call_key = ctx.operation_id or f"message_{ctx.turn}_{ctx.step}"
        precreated_child: TaskRecord | None = None
        if req.clear_context:
            from .clear_ops import clear_resident_session

            if req.message and ctx.operation_id:
                existing = await self._deps.ledger.get_child_by_call_id(
                    parent.task_id, ctx.operation_id
                )
                if existing is not None:
                    return Completed(
                        f"{cancel_note}"
                        f"[reused task_id={existing.task_id} | specialist={req.specialist} "
                        f"| status={existing.status.value}]\n"
                        "该工具调用已派发过子任务，复用原任务、未重复清空上下文。"
                    )
            if req.cancel_task_id:
                await self._runs.wait_exit(req.cancel_task_id, timeout_s=5.0)
            async with clear_resident_session(
                self,
                thread_key=parent.thread_key,
                specialist=str(req.specialist),
                allow_empty=True,
            ) as cleared:
                if not cleared.get("ok"):
                    code = str(cleared.get("code") or "clear_failed")
                    err = str(cleared.get("error") or "清空上下文失败")
                    return Completed(
                        f"{cancel_note}"
                        f"[clear_context failed | specialist={req.specialist} "
                        f"| code={code}] {err}\n未清空上下文，未派发新任务。"
                    )
                if cleared.get("already_empty"):
                    clear_note = (
                        f"[clear_context: {req.specialist} already empty]\n"
                    )
                else:
                    before = int(cleared.get("before_tokens") or 0) / 1000
                    after = int(cleared.get("after_tokens") or 0) / 1000
                    clear_note = (
                        f"[cleared {req.specialist} context: "
                        f"{before:.1f}k -> {after:.1f}k tokens]\n"
                    )
                if req.message:
                    # Enqueue while still holding the session maintenance lock
                    # so no competing message slips between clear and dispatch.
                    precreated_child = await self._deps.ledger.create_card_agent_task(
                        ChildTaskSpec(
                            parent_task_id=parent.task_id,
                            origin_event_id=parent.origin_event_id or parent.task_id,
                            origin_call_id=call_key,
                            thread_key=parent.thread_key,
                            kind=TaskKind.DISPATCH,
                            specialist=req.specialist,
                            depth=0,
                            prompt=req.render_prompt(),
                            reply_target=None,
                            async_wait=not req.wait,
                        )
                    )
        if not req.message:
            return Completed(f"{cancel_note}{clear_note}".strip())
        result = await self._execute_peer_message_child(
            parent, req, call_key=call_key, precreated_child=precreated_child
        )
        return Completed(f"{clear_note}{cancel_note}{result.content}")

    async def resolve_dm_thread_key(self, chat_id: str) -> str:
        """Resolve the active (or freshly rotated) DM topic for one chat."""
        return await self._deps.ledger.resolve_dm_thread_key(chat_id)

    async def ingest(self, envelope: IngressEnvelope) -> str:
        """Accept an inbound event and route exhaustively by ledger decision."""
        outcome = await self._ingest(envelope, grant_scope=None)
        return outcome.task_id

    async def ingest_with_outcome(
        self, envelope: IngressEnvelope
    ) -> IngestOutcome:
        """Route an inbound event and report whether it steered an active run."""
        return await self._ingest(envelope, grant_scope=None)

    async def _await_loop_activation_steer(
        self, task: TaskRecord, tagged: str, event_id: str
    ) -> bool:
        """Cooperatively yield until AgentLoop activates instead of 50ms polls."""
        deadline = time.monotonic() + 2.0
        tick = 0
        while time.monotonic() < deadline:
            await asyncio.sleep(0 if tick < 64 else 0.001)
            tick += 1
            if tick % 32 == 0:
                latest = await self._deps.ledger.get_task(task.task_id)
                if latest is None or latest.status != TaskStatus.RUNNING:
                    return False
            if await self._loop.steer(
                task.session_id, tagged, input_id=event_id
            ):
                return True
        return False

    async def _enqueue_unsteerable_followup(
        self, envelope: IngressEnvelope, task: TaskRecord
    ) -> TaskRecord:
        """Queue a fresh resident-session turn when active turn cannot steer."""
        followup = await self._deps.ledger.enqueue_resident_followup(
            ChildTaskSpec(
                parent_task_id=task.parent_task_id,
                origin_event_id=envelope.event_id,
                origin_call_id=None,
                thread_key=envelope.thread_key,
                kind=TaskKind.INGRESS,
                specialist=task.specialist,
                depth=0,
                prompt=envelope.prompt,
                reply_target=envelope.reply_target,
                workspace=envelope.requested_workspace,
                device=envelope.requested_device,
            )
        )
        await self._emit_task_started(followup)
        if str(followup.specialist) != SpecialistId.MAIN.value:
            await self._emit_dispatch_boards_for_specialist(
                str(followup.specialist), extra_thread=followup.thread_key
            )
        position = max(2, await self._queue_position(followup))
        await self._emit_state_sync(
            thread_key=envelope.thread_key,
            task=followup,
            state=StateSyncState.QUEUED,
            source=envelope.source,
            detail={
                "specialist": str(followup.specialist),
                "queue_position": position,
            },
        )
        self._runs.ensure_task(followup)
        return followup

    async def _steer_active_ingress(
        self, envelope: IngressEnvelope, task: TaskRecord
    ) -> IngestOutcome:
        pack = _lookup_pack(self._deps.packs, task.specialist)
        prompt = _expand_mention_prompt(
            _expand_skill_slash_prompt(envelope.prompt, pack)
        )
        tagged = f"{USER_STEER_PREFIX}\n{prompt}"
        steered = await self._loop.steer(
            task.session_id, tagged, input_id=envelope.event_id
        )
        if not steered and task.status == TaskStatus.RUNNING:
            steered = await self._await_loop_activation_steer(
                task, tagged, envelope.event_id
            )
        if not steered and not self._runs.buffer_steer(
            task.task_id, input_id=envelope.event_id, text=tagged
        ):
            followup = await self._enqueue_unsteerable_followup(envelope, task)
            return IngestOutcome(followup.task_id, steered=False)
        await self._emit_state_sync(
            thread_key=envelope.thread_key,
            task=task,
            state=StateSyncState.STEERED,
            source=envelope.source,
            detail={
                "text": redact_display_text(envelope.prompt),
                "origin_event_id": envelope.event_id or "",
            },
        )
        return IngestOutcome(task.task_id, steered=True)

    async def _ingest(
        self, envelope: IngressEnvelope, *, grant_scope: str | None
    ) -> IngestOutcome:
        decision = await self._deps.ledger.accept_ingress(envelope)
        if decision.action == IngressAction.DUPLICATE:
            tid = decision.task.task_id if decision.task else "duplicate"
            return IngestOutcome(tid, duplicate=True)
        if decision.task is None:
            raise RuntimeError(
                f"Ledger returned {decision.action.value} without task record"
            )
        task = decision.task
        if decision.superseded_task_id:
            self._deps.runtime.drop_task_route(decision.superseded_task_id)
        if (
            envelope.requested_model
            and decision.action != IngressAction.STEER_ACTIVE
        ):
            tid_key = str(task.task_id)
            self._turn_model_overrides[tid_key] = envelope.requested_model
            self._turn_model_overrides.move_to_end(tid_key)
            while len(self._turn_model_overrides) > 256:
                self._turn_model_overrides.popitem(last=False)
        match decision.action:
            case IngressAction.STEER_ACTIVE:
                return await self._steer_active_ingress(envelope, task)
            case IngressAction.RESUME_DECISION:
                if grant_scope is not None:
                    self._deps.runtime.grant_approval(
                        task.session_id, grant_scope, uses=1
                    )
                if str(task.specialist) != SpecialistId.MAIN.value:
                    await self._emit_dispatch_boards_for_specialist(
                        str(task.specialist), extra_thread=task.thread_key
                    )
                self._spawn_runner(task)
                return IngestOutcome(task.task_id)
            case IngressAction.START_NEW:
                queued_behind = await self._announce_new_ingress(
                    task, source=envelope.source
                )
                return IngestOutcome(task.task_id, queued=queued_behind)
            case _:
                assert_never(decision.action)

    async def _announce_new_ingress(
        self, task: TaskRecord, *, source: str
    ) -> bool:
        await self._emit_task_started(task)
        open_tasks = await self._deps.ledger.list_open_card_tasks(
            task.thread_key
        )
        card_busy = any(
            t.task_id != task.task_id and t.status == TaskStatus.RUNNING
            for t in open_tasks
        )
        spec_busy = any(
            t.task_id != task.task_id
            and str(t.specialist) == str(task.specialist)
            and t.status in TASK_EXECUTABLE_STATUSES
            and t.created_at <= task.created_at
            for t in open_tasks
        )
        position = await self._queue_position(task)
        queued_behind = card_busy or spec_busy or position > 1
        if card_busy or position > 1:
            shown_position = max(position, 2) if card_busy else position
            await self._emit_state_sync(
                thread_key=task.thread_key,
                task=task,
                state=StateSyncState.QUEUED,
                source=source,
                detail={
                    "specialist": str(task.specialist),
                    "queue_position": shown_position,
                },
            )
        if str(task.specialist) != SpecialistId.MAIN.value:
            await self._emit_dispatch_boards_for_specialist(
                str(task.specialist), extra_thread=task.thread_key
            )
        self._spawn_runner(task)
        return queued_behind

    def _spawn_runner(self, task: TaskRecord) -> None:
        self._runs.ensure_task(task)

    async def launch_watch_task(self, task: TaskRecord) -> None:
        """Start a ledger-claimed watch turn without re-running ingress."""
        await self._emit_task_started(task)
        self._spawn_runner(task)

    def _assemble_runtime_and_config(
        self,
        task: TaskRecord,
        pack: SpecialistPack,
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
        record_task_plan_taint(task.task_id, task.plan_taint)
        if task.plan_taint and str(task.specialist) != WISH_SPECIALIST:
            allowed = frozenset(
                t for t in allowed if t not in PLAN_BLOCKED_TOOLS
            ) | {"submit_plan"}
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
            base_system_prompt=pack.loop_config.system_prompt,
            specialist=str(task.specialist),
        )
        loop_cfg = _with_provider_context_window(
            replace(pack.loop_config, system_prompt=frozen_sys),
            self._provider_for(task),
        )
        registry = pack.skill_registry
        if registry is not None:
            skill_reg = ToolRegistry()
            skill_reg.register(
                SKILL_VIEW_SPEC,
                safe_skill_view(registry, allowed_roots=self._deps.skill_roots),
            )
            scoped = CompositeToolRuntime([scoped, skill_reg])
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
        outer = self._deps.runtime.wrap_outermost(
            wrapped, identity, managed_runtimes=managed
        )
        presented = self._deps.runtime.present_for_session(
            outer, identity, self._deps.tool_disclosure
        )
        return presented, loop_cfg

    def _skills_prompt_block(self, pack: SpecialistPack) -> str:
        from nika.config import SkillsConfig
        from nika.skills.catalog import render_compact_skills_block

        if pack.skill_registry is None:
            return ""
        raw_cfg = getattr(self._deps, "skills_config", None)
        defaults = SkillsConfig()
        budget = _strict_int(
            getattr(raw_cfg, "catalog_budget_chars", None),
            defaults.catalog_budget_chars,
        )
        entry = _strict_int(
            getattr(raw_cfg, "catalog_entry_chars", None),
            defaults.catalog_entry_chars,
        )
        return render_compact_skills_block(
            pack.skill_registry.list(),
            entry_max_chars=entry,
            budget_chars=budget,
        )

    async def _drain_initial_prompt(self, task: TaskRecord) -> str:
        pack = _lookup_pack(self._deps.packs, task.specialist)
        raw_prompt = task.prompt
        if task.kind == TaskKind.INGRESS:
            latest = await self._deps.ledger.get_task(task.task_id)
            if latest is not None:
                raw_prompt = latest.prompt
        base = _expand_mention_prompt(
            _expand_skill_slash_prompt(raw_prompt, pack)
        )
        queued = self._runs.pop_steers(task.task_id)
        body = (
            "\n\n".join([base, *(text for _, text in queued)])
            if queued
            else base
        )
        thread = await self._deps.ledger.get_thread(task.thread_key)
        envelope = await build_turn_envelope(self._deps.ledger, task, thread)
        if self._task_memory is not None:
            tail = self._task_memory.tail_notice(task.task_id)
            if tail:
                envelope = f"{envelope}\n\n{tail}"
        if self._deps.memory_dir is None and self._task_memory is None:
            return f"{envelope}\n\n{body}"
        source = (
            thread.source
            if thread is not None
            else task.thread_key.split(":", 1)[0]
        )
        pinned = self._deps.runtime.task_route(task.task_id)
        eff_ws = (
            pinned[0]
            if pinned is not None
            else (thread.workspace if thread is not None else None)
        )
        eff_dev = (
            pinned[1]
            if pinned is not None
            else (thread.device if thread is not None else None)
        )
        header = format_soft_awareness(
            SoftAwareness(
                specialist=str(task.specialist),
                source=source,
                workspace=eff_ws or "",
                device=eff_dev or "local",
            )
        )
        return f"{header}\n{envelope}\n\n{body}"

    def _new_card_bridge(
        self, task: TaskRecord, *, card_id: str | None = None
    ) -> PreviewProgressBridge | None:
        shared = self._shared_card_bridge(task)
        if shared is not None:
            return shared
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

        async def _agent_roster() -> list[tuple[str, str, bool]]:
            focus = await self._deps.ledger.get_focus_specialist(
                task.thread_key
            )
            agents = await self._deps.ledger.get_card_agents(task.thread_key)
            return [
                (str(t.specialist), t.status.value, str(t.specialist) == focus)
                for t in agents
                if not is_hidden_specialist(self._deps.packs, str(t.specialist))
            ]

        reply_to = (
            ""
            if target.thread_id
            else str(target.metadata.get("reply_to_message_id", "")).strip()
        )
        card = LiveStatusCardSession(
            transport=self._deps.feishu_transport,
            channel_id=reply_to or target.channel_id,
            thread_key=task.thread_key,
            clock=self._deps.clock,
            card_id=card_id,
            on_card_created=_on_card_created,
            agent_roster=_agent_roster,
            card_sync=self._deps.feishu_card_sync,
        )
        self._card_sessions[task.thread_key] = (task.task_id, card)
        label = (
            f"{task.specialist} 盲审"
            if task.kind == TaskKind.CONSULT
            else str(task.specialist)
        )
        return PreviewProgressBridge(
            card,
            label=label,
            can_finalize=lambda: self._owns_card(task),
            store=self._deps.store,
            session_id=task.session_id,
        )

    def _shared_card_bridge(
        self, task: TaskRecord
    ) -> PreviewProgressBridge | None:
        entry = self._card_sessions.get(task.thread_key)
        if entry is None or entry[1].is_finalized:
            return None
        return PreviewProgressBridge(
            entry[1],
            label=str(task.specialist),
            can_finalize=lambda: self._owns_card(task),
            store=self._deps.store,
            session_id=task.session_id,
        )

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
                store=self._deps.store,
            )
        return card_bridge

    async def _start_task_bridge(
        self, task: TaskRecord
    ) -> PreviewProgressBridge | UnifiedPreviewBridge | None:
        entry = self._card_sessions.get(task.thread_key)
        if entry is not None and entry[0] != task.task_id:
            owner = await self._deps.ledger.get_task(entry[0])
            if owner is None or owner.status != TaskStatus.RUNNING:
                self._transfer_live_card(task.thread_key, task.task_id)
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
        if latest is None or latest.stop_reason:
            return
        try:
            await TaskDeliveryOwner(latest, self._deps, bridge).notify_failure(
                error
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to notify task failure %s: %s", task_id, exc)

    async def _require_task_pack(
        self, task: TaskRecord
    ) -> SpecialistPack | None:
        current = await self._deps.ledger.get_task(task.task_id)
        if current is None or current.status == TaskStatus.FAILED:
            return None
        pack = _lookup_pack(self._deps.packs, task.specialist)
        if pack is None:
            await self._deps.ledger.set_task_status(
                task.task_id, TaskStatus.FAILED
            )
            await self._notify_task_failure(
                task.task_id, "Specialist pack is unavailable"
            )
        return pack

    def _resolve_btw_provider(self, specialist: str) -> ModelProvider:
        if self._deps.provider_resolver is not None:
            return self._deps.provider_resolver(specialist)
        return self._deps.provider

    async def start_btw(self, *, thread_key: str, question: str) -> BtwHandle:
        """Start an ephemeral read-only `/btw` run (zero ledger task writes)."""
        return await self._btw_runner.start(
            thread_key=thread_key, question=question
        )

    async def run_btw_once(self, *, thread_key: str, question: str) -> str:
        """Run `/btw` to completion and return its answer (Feishu)."""
        return await self._btw_runner.run_once(
            thread_key=thread_key, question=question
        )

    def _provider_for(self, task: TaskRecord) -> ModelProvider:
        base = (
            self._deps.provider_resolver(str(task.specialist))
            if self._deps.provider_resolver is not None
            else self._deps.provider
        )
        if str(task.specialist) == WISH_SPECIALIST:
            if (
                self._wish_provider is None
                or self._wish_provider_base is not base
            ):
                self._retire_wish_provider()
                with_params = getattr(base, "with_parameters", None)
                self._wish_provider = (
                    cast(
                        ModelProvider,
                        with_params({"reasoning_effort": "low"}),
                    )
                    if callable(with_params)
                    else base
                )
                self._wish_provider_base = base
            resolved = self._wish_provider
        else:
            resolved = base
        override = self._turn_model_overrides.get(str(task.task_id))
        if override:
            with_model = getattr(resolved, "with_model", None)
            if callable(with_model):
                return cast(ModelProvider, with_model(override))
        return resolved

    async def _run_task(self, task: TaskRecord, input_id: str | None) -> None:
        """Execute one task turn end-to-end and trigger post-settle handoff."""
        try:
            await self._run_turn(task, input_id)
        finally:
            self._turn_model_overrides.pop(str(task.task_id), None)
            self._evict_owned_card(task.thread_key, task.task_id)

    def _evict_owned_card(self, thread_key: str, task_id: str) -> None:
        entry = self._card_sessions.get(thread_key)
        if entry is not None and entry[0] == task_id:
            self._card_sessions.pop(thread_key, None)

    async def _with_task_memory(
        self, task: TaskRecord, loop_cfg: LoopConfig, thread: ThreadRecord
    ) -> LoopConfig:
        tm = self._task_memory
        if tm is None or task.kind == TaskKind.CONSULT:
            return loop_cfg
        from nika.memory.memory_ops import MEMORY_OPS_PROMPT

        ws = thread.workspace or ""
        title = thread.custom_title or ""
        watches = await self._deps.ledger.list_watches()
        own = [w for w in watches if w.owner_thread_key == task.thread_key]
        from nika.memory.memory_prefix import TaskContext

        snap = tm.snapshot(
            task.task_id,
            TaskContext(
                role=str(task.specialist),
                workspace=ws,
                context_hint=f"{ws} {title} {task.prompt[:200]}",
                watches=own,
            ),
        )
        sections = [loop_cfg.system_prompt]
        if snap:
            sections.append(snap)
        if task.kind == TaskKind.INGRESS:
            sections.append(MEMORY_OPS_PROMPT)
        return replace(loop_cfg, system_prompt="\n\n".join(sections))

    async def _bind_task_route_snapshot(self, task: TaskRecord) -> ThreadRecord:
        """Pin this task's persisted (workspace, device) in the runtime cache."""
        runtime = self._deps.runtime
        latest = await self._deps.ledger.get_task(task.task_id)
        thread = await self._deps.ledger.get_thread(task.thread_key)
        persisted_dev = (
            latest.device if latest is not None else task.device
        )
        persisted_ws = (
            latest.workspace if latest is not None else task.workspace
        )
        eff_ws = (
            persisted_ws
            if persisted_dev
            else (thread.workspace if thread is not None else None)
        )
        eff_dev = (
            persisted_dev
            if persisted_dev
            else ((thread.device or "local") if thread is not None else "local")
        )
        runtime.bind_task_route(
            task.task_id, workspace=eff_ws, device=eff_dev
        )
        if thread is None:
            return ThreadRecord(
                thread_key=task.thread_key,
                source="web",
                workspace=eff_ws,
                active_task_id=task.task_id,
                last_session_id=task.session_id,
                last_specialist=str(task.specialist),
                last_task_id=task.task_id,
                archived_at=None,
                dreamed_at=None,
                exported_at=None,
                purged_at=None,
                last_output_seq=0,
                updated_at="",
                device=eff_dev,
            )
        return replace(thread, workspace=eff_ws, device=eff_dev)

    async def _runtime_for_task(
        self,
        task: TaskRecord,
        pack: SpecialistPack,
        *,
        thread: ThreadRecord | None = None,
    ) -> tuple[ToolRuntime, LoopConfig]:
        if thread is None:
            thread = await self._bind_task_route_snapshot(task)
        tools, loop_cfg = self._assemble_runtime_and_config(task, pack)
        loop_cfg = await self._with_task_memory(task, loop_cfg, thread)
        if task.kind == TaskKind.CONSULT or str(task.specialist) in (
            SpecialistId.MAIN.value,
            WISH_SPECIALIST,
        ):
            return tools, loop_cfg
        mode = await self._deps.ledger.get_wish_chain_mode(task)
        if mode == "read_only":
            return ReadOnlyToolView(tools), loop_cfg
        return tools, loop_cfg

    async def _seed_wish_context(self, task: TaskRecord) -> None:
        if await self._deps.store.load_surface(task.session_id):
            return
        source = await self._deps.ledger.get_latest_non_wish_card_task(
            task.thread_key, exclude_task_id=task.task_id
        )
        if source is None:
            return
        await seed_wish_session(
            self._deps.store,
            source_session_id=source.session_id,
            wish_session_id=task.session_id,
        )

    @staticmethod
    async def _await_maintenance_idle(session_id: str) -> None:
        from .compact_ops import wait_maintenance_idle

        await wait_maintenance_idle(session_id)

    async def _deliver_wish_usage(
        self,
        task: TaskRecord,
        bridge: PreviewProgressBridge | UnifiedPreviewBridge | None,
    ) -> None:
        try:
            await TaskDeliveryOwner(task, self._deps, bridge).deliver(
                FinalMessage(
                    final_message_id=new_id("wish"),
                    session_id=task.session_id,
                    turn=1,
                    step=1,
                    content=WISH_USAGE_TEXT,
                )
            )
        finally:
            self._bridges.pop(task.session_id, None)
            await self._release_turn_resources(task.session_id, task.task_id)

    async def _spawn_wish_main_followup(
        self, settled: TaskRecord, *, start: bool = True
    ) -> None:
        if (
            str(settled.specialist) != WISH_SPECIALIST
            or settled.status != TaskStatus.DONE
            or settled.report_status == ReportStatus.HANDOFF
            or not extract_wish_body(settled.prompt)
        ):
            return
        mission = (settled.summary or "").strip()
        if not mission:
            return
        reply_target = settled.reply_target or (
            await self._deps.ledger.get_thread_reply_target(settled.thread_key)
        )
        followup = await self._deps.ledger.enqueue_wish_main_followup(
            ChildTaskSpec(
                parent_task_id=settled.task_id,
                origin_event_id=settled.origin_event_id or settled.task_id,
                origin_call_id=wish_mission_call_id(settled.task_id),
                thread_key=settled.thread_key,
                kind=TaskKind.DISPATCH,
                specialist=SpecialistId.MAIN,
                depth=0,
                prompt=(
                    f"[wish 放大任务书]\n{mission}\n\n"
                    f"[原始愿望]\n{settled.prompt}"
                ),
                reply_target=reply_target,
            )
        )
        if not start or followup.status != TaskStatus.QUEUED:
            return
        running_main = await self._deps.ledger.get_running_specialist_task(
            settled.thread_key, SpecialistId.MAIN.value
        )
        if running_main is None:
            self._transfer_live_card(settled.thread_key, followup.task_id)
        await self._emit_focus_switch(
            settled.thread_key,
            followup,
            specialist=SpecialistId.MAIN.value,
            source="wish_mission",
            from_specialist=WISH_SPECIALIST,
        )
        await self._emit_task_started(followup)
        self._runs.ensure_task(followup)

    async def _run_turn(self, task: TaskRecord, input_id: str | None) -> None:
        pack = await self._require_task_pack(task)
        if pack is None:
            return
        if task.kind != TaskKind.CONSULT and (
            await self._deps.ledger.has_pending_decision(
                task.thread_key,
                str(task.specialist),
                exclude_task_id=task.task_id,
            )
        ):
            return
        (
            started,
            granted_scope,
        ) = await self._deps.ledger.mark_task_running_with_grant(task.task_id)
        if not started:
            return
        created = datetime.fromisoformat(task.created_at.replace("Z", "+00:00"))
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        wait_stage = (
            "turn.recovery_wait"
            if task.task_id in self._recovery_task_ids
            else "turn.queue_wait"
        )
        self._recovery_task_ids.discard(task.task_id)
        observe_ms(
            wait_stage,
            max(0.0, (datetime.now(UTC) - created).total_seconds() * 1000.0),
        )
        if (
            granted_scope
            and not granted_scope.startswith("native:")
            and not self._deps.runtime.has_approval(
                task.session_id, granted_scope
            )
        ):
            self._deps.runtime.grant_approval(
                task.session_id, granted_scope, uses=1
            )
            self._deps.runtime.bind_task_grant(task.session_id, granted_scope)
        ui_visible = (
            task.kind != TaskKind.CONSULT
            and str(task.specialist) != SpecialistId.MAIN.value
            and (
                task.reply_target is None
                or task.reply_target.kind != ReplyKind.POCKET_CALLBACK
            )
        )
        if ui_visible:
            running_task = await self._deps.ledger.get_task(task.task_id)
            started_at = (
                running_task.updated_at
                if running_task is not None
                else task.updated_at
            )
            await self._emit_state_sync(
                thread_key=task.thread_key,
                task=task,
                state=StateSyncState.RUNNING,
                source="runner",
                detail={
                    "specialist": str(task.specialist),
                    "started_at": started_at,
                },
            )
            await self._emit_dispatch_boards_for_specialist(
                str(task.specialist), extra_thread=task.thread_key
            )
        bridge = await self._start_task_bridge(task)
        provider = self._provider_for(task)
        from nika.models.models import USAGE_LINEAGE

        lineage_token = USAGE_LINEAGE.set(
            (task.thread_key, task.task_id, task.watch_id or "")
        )
        try:
            if str(task.specialist) == WISH_SPECIALIST:
                try:
                    if not extract_wish_body(task.prompt):
                        await self._deliver_wish_usage(task, bridge)
                        return
                    await self._seed_wish_context(task)
                except Exception as exc:
                    logger.exception(
                        "Wish setup for task %s crashed", task.task_id
                    )
                    try:
                        await self._deps.ledger.set_task_status(
                            task.task_id, TaskStatus.FAILED
                        )
                        await self._notify_task_failure(
                            task.task_id,
                            f"{type(exc).__name__}: {exc}",
                            bridge,
                        )
                    finally:
                        self._bridges.pop(task.session_id, None)
                        try:
                            if bridge is not None:
                                await bridge.flush()
                        finally:
                            await self._release_turn_resources(
                                task.session_id, task.task_id
                            )
                    return
            thread = await self._bind_task_route_snapshot(task)
            tools, loop_cfg = await self._runtime_for_task(
                task, pack, thread=thread
            )
            if isinstance(bridge, UnifiedPreviewBridge):
                bridge.set_context_config(
                    context_window=loop_cfg.context_window,
                    output_reserve=loop_cfg.output_reserve,
                    base_overhead_bytes=_runtime_overhead_bytes(
                        loop_cfg, tools
                    ),
                )
            skills_block = self._skills_prompt_block(pack)
            wt_header = ""
            wt_manager = getattr(self._deps, "worktrees", None)
            if (
                wt_manager is not None
                and str(task.specialist) == SpecialistId.CODER.value
                and task.kind != TaskKind.CONSULT
            ):
                try:
                    wt_info = await wt_manager.ensure_for_turn(task, thread)
                except Exception:
                    logger.exception(
                        "Worktree setup failed for %s", task.task_id
                    )
                    wt_info = None
                if wt_info is not None:
                    from nika.workspace.worktrees import format_worktree_context

                    wt_header = f"{format_worktree_context(wt_info)}\n\n"
                elif thread is not None and thread.workspace:
                    wt_header = (
                        "[WorktreeContext] 当前绑定工作区不是可用的非裸 Git 仓库，"
                        "未启用独立 worktree（直接在工作区读写）。\n\n"
                    )
            initial_input = await self._drain_initial_prompt(task)
            if wt_header:
                initial_input = f"{wt_header}{initial_input}"
            TOOL_PROVENANCE.set_bootstrap(
                task.session_id, loop_cfg.bootstrap_messages
            )
            from nika.core.compaction_v2 import wrap_provider_for_compaction_v2
            from nika.runtime.compact_ops import make_alive_task_filter

            turn_provider = wrap_provider_for_compaction_v2(
                provider,
                context_window=loop_cfg.context_window,
                alive_task_ids=make_alive_task_filter(self._deps.ledger),
            )
            ctx = TurnContext(
                session_id=task.session_id,
                initial_input=f"{skills_block}{initial_input}",
                config=loop_cfg,
                store=self._deps.store,
                provider=turn_provider,
                tools=tools,
                delivery=TaskDeliveryOwner(task, self._deps, bridge),
                input_id=input_id or task.origin_event_id or task.task_id,
                preview=bridge,
            )
            outcome = await self._execute_turn_safely(task.task_id, ctx, bridge)
            await self._deps.runtime.run_turn_end_hook(
                {
                    "task_id": task.task_id,
                    "session_id": task.session_id,
                    "specialist": str(task.specialist),
                    "status": outcome.status.value,
                    "cwd": os.getcwd(),
                }
            )
            latest = await self._finalize_non_delivered_outcome(
                task.task_id,
                outcome.status,
                bridge=bridge,
                error=outcome.error or "",
            )
            if latest is not None:
                await self._spawn_handoff_target(latest)
                await self._spawn_wish_main_followup(latest)
        finally:
            USAGE_LINEAGE.reset(lineage_token)
            if self._task_memory is not None:
                self._task_memory.release_task(task.task_id)
            if ui_visible:
                await self._emit_dispatch_boards_for_specialist(
                    str(task.specialist), extra_thread=task.thread_key
                )

    async def _stopped_before_loop(self, task_id: str) -> bool:
        latest = await self._deps.ledger.get_task(task_id)
        return latest is None or latest.status in (
            TaskStatus.FAILED,
            TaskStatus.INTERRUPTED,
        )

    @staticmethod
    def _pre_loop_cancelled(session_id: str) -> TurnOutcome:
        return TurnOutcome(
            status=TurnStatus.CANCELLED,
            session_id=session_id,
            turn=0,
            step=0,
            error="Cancelled before turn start",
        )

    async def _execute_turn_safely(
        self,
        task_id: str,
        ctx: TurnContext,
        bridge: PreviewProgressBridge | UnifiedPreviewBridge | None,
    ) -> TurnOutcome:
        """Run nextloop turn, mark FAILED on unhandled crash, and always clean up."""
        self._live_prefix_sessions.add(ctx.session_id)
        try:
            await self._await_maintenance_idle(ctx.session_id)
            if await self._stopped_before_loop(task_id):
                return self._pre_loop_cancelled(ctx.session_id)
            start_fn = getattr(ctx.tools, "start", None)
            if callable(start_fn):
                await start_fn()
            if await self._stopped_before_loop(task_id):
                return self._pre_loop_cancelled(ctx.session_id)
            await self._repair_unclosed_turns_before_run(ctx.session_id)
            latest = await self._deps.ledger.get_task(task_id)
            grant = (latest.granted_approval_scope if latest else "") or ""
            if grant.startswith("native:") or (
                await self._deps.ledger.has_pending_native_approval(
                    ctx.session_id
                )
            ):
                from nextloop.events.approval import pending_approval

                history = await self._deps.store.load_recovery(ctx.session_id)
                request = pending_approval(history)
                if request is not None:
                    if grant == f"native:{request.approval_id}":
                        return await self._loop.resume(
                            replace(ctx, initial_input=""),
                            decisions={
                                item.operation_id: True
                                for item in request.items
                            },
                            reject_all=False,
                        )
                    return await self._loop.resume(
                        ctx, decisions=None, reject_all=True
                    )
            return await self._loop.run(ctx)
        except asyncio.CancelledError:
            latest = await self._deps.ledger.get_task(task_id)
            # On daemon shutdown leave in-flight tasks RUNNING/QUEUED so the
            # next process startup recovers their sessions (closing open turns
            # and redelivering pending finals) instead of stranding them FAILED.
            if (
                not self._closing
                and latest is not None
                and latest.status
                not in (
                    TaskStatus.DONE,
                    TaskStatus.NEED_DECISION,
                    TaskStatus.BLOCKED,
                )
            ):
                await self._deps.ledger.set_task_status(
                    task_id, TaskStatus.FAILED
                )
            raise
        except Exception as exc:
            logger.exception("Turn for task %s crashed", task_id)
            changed = await self._deps.ledger.set_task_status(
                task_id, TaskStatus.FAILED
            )
            if not changed:
                await self._deps.ledger.mark_wake_turn_failed(task_id)
            await self._notify_task_failure(
                task_id, f"{type(exc).__name__}: {exc}", bridge
            )
            raise
        finally:
            await self._cleanup_turn(ctx, task_id, bridge)

    async def _cleanup_turn(
        self,
        ctx: TurnContext,
        task_id: str,
        bridge: PreviewProgressBridge | UnifiedPreviewBridge | None,
    ) -> None:
        self._bridges.pop(ctx.session_id, None)
        self._live_prefix_sessions.discard(ctx.session_id)
        try:
            if bridge is not None:
                await bridge.flush()
        finally:
            try:
                close_fn = getattr(ctx.tools, "close", None)
                if callable(close_fn):
                    await close_fn()
            finally:
                await self._release_turn_resources(ctx.session_id, task_id)

    async def _release_turn_resources(
        self, session_id: str, task_id: str
    ) -> None:
        leftover = await self._deps.ledger.consume_task_grant_on_close(task_id)
        if leftover:
            self._deps.runtime.revoke_task_grant(session_id, leftover)
        latest = await self._deps.ledger.get_task(task_id)
        if latest is None or latest.status in (
            TaskStatus.FAILED,
            TaskStatus.INTERRUPTED,
        ):
            self._release_prefix(session_id)
        elif latest.status == TaskStatus.DONE:
            self._complete_prefix(session_id)
        if latest is None or latest.status in (
            TaskStatus.DONE,
            TaskStatus.FAILED,
            TaskStatus.INTERRUPTED,
            TaskStatus.BLOCKED,
        ):
            self._deps.runtime.clear_task_route(task_id)
        if latest is not None and latest.status in (
            TaskStatus.DONE,
            TaskStatus.FAILED,
        ):
            self._deps.runtime.cleanup_session(session_id)
        else:
            self._deps.runtime.cleanup_execution(session_id)
        self._kick_search_index()

    async def _settle_cancelled_card(
        self, bridge: PreviewProgressBridge | UnifiedPreviewBridge | None
    ) -> None:
        card_bridge = (
            bridge.card_bridge
            if isinstance(bridge, UnifiedPreviewBridge)
            else bridge
        )
        if card_bridge is not None and card_bridge.can_finalize():
            await card_bridge.card.finalize("⏹ 已停止执行")

    async def _emit_wake_retry_exhausted(self, task_id: str) -> None:
        latest = await self._deps.ledger.get_task(task_id)
        if (
            latest is None
            or latest.wake_retries != MAX_ASYNC_WAKE_RETRIES + 1
            or not str(latest.origin_call_id or "").startswith("peer_reply_")
            or self._deps.event_bus is None
        ):
            return
        try:
            await self._deps.event_bus.emit(
                thread_key=latest.thread_key,
                task_id=latest.task_id,
                session_id=latest.session_id,
                specialist=str(latest.specialist),
                kind="error",
                payload={
                    "text": (
                        "异步回包唤醒自动重试已达上限（"
                        f"{MAX_ASYNC_WAKE_RETRIES} 次），已停止重排。"
                    ),
                    "reason": "async_wake_retry_exhausted",
                    "wake_retries": latest.wake_retries,
                },
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Failed to emit wake retry exhaustion for %s: %s", task_id, exc
            )

    async def _schedule_wake_retry_or_report(self, task_id: str) -> None:
        if self._closing:
            return
        latest = await self._deps.ledger.get_task(task_id)
        if (
            latest is None
            or latest.stop_reason
            or not str(latest.origin_call_id or "").startswith("peer_reply_")
        ):
            return
        if latest.wake_retries > MAX_ASYNC_WAKE_RETRIES:
            await self._emit_wake_retry_exhausted(task_id)
            return
        self._kick_wake_retry()

    async def _handle_terminal_failure(
        self,
        task_id: str,
        session_id: str,
        status: TurnStatus,
        bridge: PreviewProgressBridge | UnifiedPreviewBridge | None,
        error: str,
    ) -> None:
        self._deps.runtime.cleanup_session(session_id)
        if status != TurnStatus.CANCELLED:
            await self._notify_task_failure(
                task_id, error or f"Turn {status.value}", bridge
            )
            await self._schedule_wake_retry_or_report(task_id)
        else:
            await self._settle_cancelled_card(bridge)

    async def _finalize_non_delivered_outcome(
        self,
        task_id: str,
        status: TurnStatus,
        *,
        bridge: PreviewProgressBridge | UnifiedPreviewBridge | None = None,
        error: str = "",
    ) -> TaskRecord | None:
        latest = await self._deps.ledger.get_task(task_id)
        if latest is None:
            return None
        if status == TurnStatus.FAILED and latest.status != TaskStatus.RUNNING:
            marked = await self._deps.ledger.mark_wake_turn_failed(task_id)
            if marked is not None and marked.status == TaskStatus.FAILED:
                await self._schedule_wake_retry_or_report(task_id)
            return marked
        if latest.status != TaskStatus.RUNNING:
            return latest
        next_status = {
            TurnStatus.APPROVAL_PENDING: TaskStatus.NEED_DECISION,
            TurnStatus.BLOCKED: TaskStatus.BLOCKED,
            TurnStatus.DELIVERY_UNKNOWN: TaskStatus.BLOCKED,
            TurnStatus.CANCELLED: TaskStatus.FAILED,
            TurnStatus.FAILED: TaskStatus.FAILED,
        }.get(status)
        if next_status is None:
            return None
        waiting_json = ""
        if next_status == TaskStatus.NEED_DECISION:
            brief = await build_approval_brief(latest, self._deps.store)
            waiting_json = encode_waiting_approval(
                brief, requested_at=utc_now()
            )
        changed = await self._deps.ledger.set_task_status(
            task_id, next_status, waiting_approval_json=waiting_json
        )
        if not changed:
            return await self._deps.ledger.get_task(task_id)
        if next_status in (TaskStatus.FAILED, TaskStatus.INTERRUPTED):
            self._release_prefix(latest.session_id)
        if next_status == TaskStatus.FAILED:
            await self._handle_terminal_failure(
                task_id, latest.session_id, status, bridge, error
            )
        return None

    async def _recover_running_task(
        self, task: TaskRecord, *, online: bool = True
    ) -> str:
        """Attempt nextloop redelivery for one interrupted RUNNING task."""
        card_bridge = (
            self._new_card_bridge(task, card_id=task.live_card_id)
            if task.live_card_id
            else None
        )
        bridge = self._with_event_bridge(task, card_bridge)
        try:
            return await self._redeliver_running_task(
                task, bridge, online=online
            )
        finally:
            if bridge is not None:
                await bridge.flush()
            self._evict_owned_card(task.thread_key, task.task_id)
            if str(task.origin_call_id or "").startswith("peer_reply_"):
                await self._schedule_wake_retry_or_report(task.task_id)

    async def _redeliver_running_task(
        self,
        task: TaskRecord,
        bridge: PreviewProgressBridge | UnifiedPreviewBridge | None,
        *,
        online: bool = True,
    ) -> str:
        if task.stop_reason:
            return "failed"
        owner = TaskDeliveryOwner(task, self._deps, bridge, offline=not online)
        try:
            await self._await_maintenance_idle(task.session_id)
            outcome = await self._loop.recover(
                task.session_id,
                self._deps.store,
                owner,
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
            return "redelivered" if online else "offline_deferred"
        if outcome.delivery_unknown_final_ids:
            await self._deps.ledger.set_task_status(
                task.task_id, TaskStatus.BLOCKED
            )
            return "blocked"
        from nextloop.events.approval import pending_approval

        history = await self._deps.store.load_recovery(task.session_id)
        if pending_approval(history) is not None:
            latest = await self._deps.ledger.get_task(task.task_id)
            brief = await build_approval_brief(latest or task, self._deps.store)
            snap = encode_waiting_approval(brief, requested_at=utc_now())
            changed = await self._deps.ledger.set_task_status(
                task.task_id,
                TaskStatus.NEED_DECISION,
                waiting_approval_json=snap,
            )
            if changed and online:
                try:
                    await owner.notify_native_approval(brief)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "Native approval card deferred for %s: %s",
                        task.task_id,
                        exc,
                    )
            return "need_decision"
        changed = await self._deps.ledger.set_task_status(
            task.task_id, TaskStatus.INTERRUPTED
        )
        self._release_prefix(task.session_id)
        if (
            changed
            and online
            and task.report_status == ReportStatus.NEED_DECISION
        ):
            await self._notify_task_failure(
                task.task_id,
                "审批请求在生成最终回复前被进程重启中断，请回复继续或重新发起。",
                bridge,
            )
        await self._emit_state_sync(
            thread_key=task.thread_key,
            task=task,
            state=StateSyncState.INTERRUPTED,
            source="system",
            detail={"resumable": True},
        )
        return "failed"

    async def _recover_waiting_approval_task(
        self, task: TaskRecord, *, online: bool
    ) -> str:
        """Redeliver pending FinalMessage or interrupt pre-final approval."""
        from nextloop.events.approval import pending_approval
        from nextloop.events.repair import pending_final_messages

        if task.stop_reason:
            return "failed"
        events = await self._deps.store.load_recovery(task.session_id)
        pending = pending_final_messages(events)
        native_req = None if pending else pending_approval(events)
        card_bridge = (
            self._new_card_bridge(task, card_id=task.live_card_id)
            if task.live_card_id
            else None
        )
        bridge = self._with_event_bridge(task, card_bridge)
        try:
            if pending:
                await self._await_maintenance_idle(task.session_id)
                outcome = await self._loop.recover(
                    task.session_id,
                    self._deps.store,
                    TaskDeliveryOwner(
                        task, self._deps, bridge, offline=not online
                    ),
                    force=True,
                )
                if outcome.delivered_final_ids:
                    return "redelivered" if online else "offline_deferred"
                if outcome.delivery_unknown_final_ids:
                    await self._deps.ledger.set_task_status(
                        task.task_id, TaskStatus.BLOCKED
                    )
                    return "blocked"
            has_nd_event = await self._deps.ledger.has_output_event(
                task.task_id, "need_decision"
            )
            if native_req is not None:
                has_outbox = await self._deps.ledger.has_outbox_intent(
                    task.task_id, kind="need_decision"
                )
                if online and not (has_nd_event and has_outbox):
                    brief = await build_approval_brief(task, self._deps.store)
                    try:
                        await TaskDeliveryOwner(
                            task, self._deps, bridge
                        ).notify_native_approval(brief)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "Native approval card deferred for %s: %s",
                            task.task_id,
                            exc,
                        )
                return "need_decision"
            if task.final_message_id or has_nd_event:
                # Final message was already delivered/settled (e.g. by an
                # earlier recover_offline run); leave approval intact and let
                # _drain_pending_outbox flush any unsent outbound rows.
                return "waiting"
            changed = await self._deps.ledger.set_task_status(
                task.task_id, TaskStatus.INTERRUPTED
            )
            if changed:
                self._release_prefix(task.session_id)
                if online:
                    await self._notify_task_failure(
                        task.task_id,
                        "审批请求在生成最终回复前被进程重启中断，"
                        "请回复继续或重新发起。",
                        bridge,
                    )
                await self._emit_state_sync(
                    thread_key=task.thread_key,
                    task=task,
                    state=StateSyncState.INTERRUPTED,
                    source="system",
                    detail={
                        "resumable": True,
                        "reason": "approval_before_final",
                    },
                )
            return "failed"
        except Exception:
            logger.exception(
                "Failed to recover waiting approval task %s",
                task.task_id,
            )
            return "failed"
        finally:
            if bridge is not None:
                await bridge.flush()
            self._evict_owned_card(task.thread_key, task.task_id)

    async def _send_outbox_row(
        self, row: OutboxRecord, task: TaskRecord | None
    ) -> str:
        target = row.reply_target
        if target is None or target.kind == ReplyKind.WEB_ONLY:
            return ""
        if row.chunk_index < 0:
            from nika.im.feishu import OutboundMediaTransport
            from nika.im.outbound import is_native_feishu_image

            tx = self._deps.feishu_transport
            store = self._deps.attachments
            if store is None or not isinstance(tx, OutboundMediaTransport):
                return ""
            try:
                meta = json.loads(row.text)
            except ValueError:
                return ""
            if not isinstance(meta, dict):
                return ""
            ref = store.get_ref(str(meta.get("attachment_id") or ""))
            if ref is None:
                return ""
            data = await asyncio.to_thread(store.resolve_path(ref).read_bytes)
            filename = str(meta.get("filename") or ref.filename)
            mime = str(meta.get("mime") or ref.mime_type)
            dest = _reply_dest(target)
            if is_native_feishu_image(filename, mime):
                return await tx.send_image(dest, data, filename)
            return await tx.send_file(dest, data, filename, mime)
        if target.kind == ReplyKind.FEISHU_CARD:
            tx = self._deps.feishu_transport
            if row.kind == "error":
                state = CardState.ERROR
            elif (
                row.kind == "need_decision"
                and task is not None
                and task.status == TaskStatus.NEED_DECISION
            ):
                state = CardState.NEED_DECISION
            else:
                state = CardState.FINAL
            approval_id = (
                task.task_id
                if (
                    state == CardState.NEED_DECISION
                    and row.chunk_index == 0
                    and task is not None
                )
                else ""
            )
            meta = CardMeta(
                thread_key=row.thread_key,
                state=state if row.chunk_index == 0 else CardState.FINAL,
                approval_id=approval_id,
                footer=row.footer if row.chunk_index == 0 else "",
            )
            card_id = task.live_card_id if task is not None else ""
            if row.chunk_index == 0 and card_id:
                if isinstance(tx, ActionCardTransport):
                    await tx.patch_action_card(card_id, row.text, meta=meta)
                else:
                    await tx.patch_card(card_id, row.text)
                return card_id
            dest = _reply_dest(target)
            if isinstance(tx, IdempotentCardTransport):
                return await tx.send_card_idempotent(
                    dest,
                    row.text,
                    idempotency_key=row.idempotency_key,
                    meta=meta,
                )
            if isinstance(tx, ActionCardTransport):
                return await tx.send_action_card(dest, row.text, meta=meta)
            return await tx.send_card(dest, row.text)
        if target.kind == ReplyKind.FEISHU_COMMENT:
            cid = str(target.metadata.get("comment_id", "")).strip()
            return await self._deps.feishu_transport.reply_comment(
                target.channel_id, cid, row.text
            )
        if target.kind == ReplyKind.POCKET_CALLBACK:
            if self._deps.pocket_callback_sender is None:
                return ""
            await self._deps.pocket_callback_sender(
                PocketCallbackNotice(target, row.text, row.alert_reason)
            )
        return ""

    async def _record_outbox_drain_failure(
        self, row: OutboxRecord, exc: Exception, claim: str
    ) -> None:
        failure = classify_outbox_failure(
            exc,
            attempts=row.attempts + 1,
            remote_dedup=supports_remote_dedup(
                self._deps.feishu_transport, row.reply_target
            ),
        )
        await self._deps.ledger.mark_outbox_attempt_failed(
            row.outbox_id,
            failure.detail,
            claim=claim,
            terminal=failure.terminal,
        )
        if failure.terminal:
            logger.error(
                "Outbox row %s reached terminal failed state: %s",
                row.outbox_id,
                failure.detail,
            )
        else:
            logger.warning(
                "Outbox drain deferred %s: %s", row.outbox_id, failure.detail
            )

    async def _drain_pending_outbox(self) -> int:
        """Flush pending outbound intents from crashes or send errors."""
        async with self._outbox_drain_lock:
            rows = await self._deps.ledger.list_pending_outbox()
            sent = 0
            for row in rows:
                task = (
                    await self._deps.ledger.get_task(row.task_id)
                    if row.task_id
                    else None
                )
                if task is not None and task.stop_reason:
                    await self._deps.ledger.supersede_outbox_for_task(
                        task.task_id
                    )
                    continue
                if task is None:
                    await self._deps.ledger.supersede_outbox_row(row.outbox_id)
                    continue
                if (
                    row.kind == "need_decision"
                    and task.status != TaskStatus.NEED_DECISION
                ):
                    await self._deps.ledger.supersede_outbox_for_task(
                        task.task_id, kind="need_decision"
                    )
                    continue
                if row.kind != "error" and task.status in (
                    TaskStatus.FAILED,
                    TaskStatus.INTERRUPTED,
                    TaskStatus.QUEUED,
                ):
                    await self._deps.ledger.supersede_outbox_for_task(
                        task.task_id, kind=row.kind
                    )
                    continue
                claim = await self._deps.ledger.claim_outbox_intent(
                    row.outbox_id
                )
                if not claim:
                    continue
                try:
                    ext_id = await self._send_outbox_row(row, task)
                except Exception as exc:  # noqa: BLE001
                    await self._record_outbox_drain_failure(row, exc, claim)
                    continue
                except BaseException:
                    await asyncio.shield(
                        self._deps.ledger.release_outbox_claim(
                            row.outbox_id, claim=claim
                        )
                    )
                    raise
                await self._deps.ledger.mark_outbox_sent(
                    row.outbox_id, external_id=ext_id or "", claim=claim
                )
                if (
                    task is not None
                    and row.chunk_index == 0
                    and ext_id
                    and row.reply_target is not None
                    and row.reply_target.kind == ReplyKind.FEISHU_CARD
                    and not task.live_card_id
                ):
                    await self._deps.ledger.set_live_card_id(
                        task.task_id, ext_id
                    )
                if task.final_message_id:
                    await self._deps.ledger.ack_sent_outbox_for_task(
                        task.task_id
                    )
                elif (
                    task.status == TaskStatus.BLOCKED
                    and row.kind == "final"
                    and row.chunk_index == 0
                ):
                    from nextloop.events.repair import pending_final_messages

                    history = await self._deps.store.load_recovery(
                        task.session_id
                    )
                    pending = pending_final_messages(history)
                    if pending:
                        await self._deps.ledger.settle_delivered(
                            task.task_id,
                            pending[-1].final_message_id,
                            row.text,
                            policy=SettlePolicy(
                                release_thread=False,
                                promote_handoff=False,
                            ),
                        )
                        self._deps.runtime.cleanup_session(task.session_id)
                sent += 1
            return sent

    async def _resume_queued_online(self, task: TaskRecord) -> bool:
        if (
            task.kind == TaskKind.CONSULT
            or task.specialist not in self._deps.packs
        ):
            await self._deps.ledger.set_task_status(
                task.task_id, TaskStatus.FAILED
            )
            return False
        self._spawn_runner(task)
        return True

    async def _fail_orphan_consult(self, task: TaskRecord) -> bool:
        if task.kind != TaskKind.CONSULT:
            return False
        await self._deps.ledger.set_task_status(task.task_id, TaskStatus.FAILED)
        return True

    async def _defer_orchestrated_children(
        self, running: list[TaskRecord], open_ids: set[str], *, online: bool
    ) -> tuple[list[TaskRecord], list[str]]:
        outcomes: list[str] = []
        parents: list[TaskRecord] = []
        for t in running:
            if t.kind == TaskKind.DISPATCH and t.parent_task_id in open_ids:
                outcomes.append(
                    await self._recover_and_watch_running(
                        t, attach_watchers=online, online=online
                    )
                )
            else:
                parents.append(t)
        return parents, outcomes

    def _is_detached_async_child(
        self, task: TaskRecord, parent: TaskRecord | None
    ) -> bool:
        if task.kind != TaskKind.DISPATCH or not task.parent_task_id:
            return False
        call_id = str(task.origin_call_id or "")
        if call_id == f"handoff_{task.parent_task_id}" or call_id.startswith(
            "peer_reply_"
        ):
            return False
        return task.async_wait and (
            parent is not None and parent.specialist == SpecialistId.MAIN
        )

    async def _reattach_async_watcher(
        self, parent: TaskRecord | None, child: TaskRecord
    ) -> None:
        if parent is None or not self._is_detached_async_child(child, parent):
            return
        reply = await self._deps.ledger.get_child_by_call_id(
            child.task_id, f"peer_reply_{child.task_id}"
        )
        if reply is not None and reply.status == TaskStatus.DONE:
            return
        self._track_async_watcher(parent, child)

    async def _is_orphaned_dispatch(self, task: TaskRecord) -> bool:
        if task.kind != TaskKind.DISPATCH or not task.parent_task_id:
            return False
        parent = await self._deps.ledger.get_task(task.parent_task_id)
        if parent is None:
            return True
        if (
            task.origin_call_id == f"handoff_{task.parent_task_id}"
            and parent.status == TaskStatus.DONE
            and parent.report_status == ReportStatus.HANDOFF
        ):
            return False
        if is_wish_mission_call(task.origin_call_id):
            return parent.status != TaskStatus.DONE
        if str(task.origin_call_id or "").startswith("peer_reply_"):
            return bool(parent.stop_reason) or parent.status not in (
                TaskStatus.DONE,
                TaskStatus.NEED_DECISION,
                TaskStatus.BLOCKED,
                TaskStatus.INTERRUPTED,
                TaskStatus.FAILED,
            )
        if self._is_detached_async_child(task, parent):
            return False
        return parent.status not in (
            TaskStatus.QUEUED,
            TaskStatus.RUNNING,
        )

    async def _resume_and_watch_queued(self, task: TaskRecord) -> int:
        resumed = await self._resume_queued_online(task)
        if resumed and task.parent_task_id:
            parent = await self._deps.ledger.get_task(task.parent_task_id)
            await self._reattach_async_watcher(parent, task)
        return int(resumed)

    async def _recover_queued(self, *, resume_queued: bool) -> tuple[int, int]:
        remaining = await self._deps.ledger.list_unfinished_tasks()
        queued = [t for t in remaining if t.status == TaskStatus.QUEUED]
        resumable: list[TaskRecord] = []
        orphans = 0
        for t in queued:
            if await self._is_orphaned_dispatch(t):
                await self._deps.ledger.set_task_status(
                    t.task_id, TaskStatus.INTERRUPTED
                )
                orphans += 1
            else:
                resumable.append(t)
        if resume_queued:
            resumed = sum(
                [await self._resume_and_watch_queued(t) for t in resumable]
            )
            return resumed, orphans
        failed = sum([await self._fail_orphan_consult(t) for t in resumable])
        return 0, orphans + failed

    async def _recover_and_watch_running(
        self,
        task: TaskRecord,
        *,
        attach_watchers: bool,
        online: bool = True,
    ) -> str:
        outcome = await self._recover_running_task(task, online=online)
        if attach_watchers and task.parent_task_id:
            parent = await self._deps.ledger.get_task(task.parent_task_id)
            latest = await self._deps.ledger.get_task(task.task_id)
            if latest is not None:
                await self._reattach_async_watcher(parent, latest)
        return outcome

    async def _recover_unwoken_async_replies(self) -> None:
        pending = await self._deps.ledger.list_unwoken_detached_children()
        for child, parent in pending:
            self._track_async_watcher(parent, child)

    async def _recover_wish_followups(self) -> None:
        pending = await self._deps.ledger.list_unfollowed_done_wish_tasks()
        for settled in pending:
            await self._spawn_wish_main_followup(settled, start=False)

    async def _session_has_open_turns(self, session_id: str) -> bool:
        """True when the store has committed events with an unclosed turn."""
        load_state = getattr(self._deps.store, "load_session_state", None)
        if not callable(load_state):
            return False
        if await load_state(session_id) is not None:
            return False
        # load_session_state returns None when summary.open_turns is non-empty
        # (or when the session has no events yet).
        return await read_last_seq(self._deps.store, session_id) > 0

    async def _repair_unclosed_turns_before_run(self, session_id: str) -> None:
        """Close orphaned historical turns before starting a new turn.

        Uses a no-op delivery owner: replaying an old turn's pending
        FinalMessage through the current task's owner would misdeliver it as
        the new reply and prematurely settle the new RUNNING task as DONE.
        """
        try:
            if not await self._session_has_open_turns(session_id):
                return
            logger.warning(
                "Repairing unclosed historical turn(s) in session %s "
                "before starting new turn",
                session_id,
            )
            await self._loop.recover(
                session_id, self._deps.store, _NoopDeliveryOwner(), force=True
            )
        except RuntimeError as exc:
            if not _is_active_turn_error(exc):
                logger.exception(
                    "Pre-turn repair failed for session %s; continuing with "
                    "request-layer tool pairing fallback",
                    session_id,
                )
                return
            # Pre-turn repair runs on the session that is about to take over;
            # the live turn owns it, so just skip without recording a marker
            # (unlike startup sweeps, there is no retry bookkeeping here).
            logger.warning(
                "Skipping pre-turn repair for session %s: a turn is "
                "already active",
                session_id,
            )
        except Exception:
            # Degrade to Loop.run + the request-layer tool pairing guard rather
            # than bricking the session when legacy history cannot be repaired.
            logger.exception(
                "Pre-turn repair failed for session %s; continuing with "
                "request-layer tool pairing fallback",
                session_id,
            )

    async def _candidate_open_turn_sessions(self) -> tuple[str, ...] | None:
        """Read session_meta.open_turns when sharing the ledger's SQLite DB."""

        def _query(
            conn: sqlite3.Connection, _seq: int
        ) -> tuple[str, ...] | None:
            has_meta = conn.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type = 'table' AND name = 'session_meta'"
            ).fetchone()
            if has_meta is None:
                return None
            rows = conn.execute(
                "SELECT session_id FROM session_meta "
                "WHERE json_valid(summary_json) "
                "AND COALESCE(json_array_length("
                "json_extract(summary_json, '$.open_turns')), 0) > 0"
            ).fetchall()
            return tuple(str(row[0]) for row in rows)

        _, sessions = await self._deps.ledger.read_snapshot(_query)
        return sessions

    async def _recover_unclosed_sessions(self, skip_sessions: set[str]) -> None:
        """Repair sessions left with open turns after tasks settled FAILED.

        Shutdown cancellation or SIGKILL can mark a task FAILED before its
        turn/end is committed; startup recovery of RUNNING tasks alone misses
        those sessions, leaving dangling tool_calls that permanently 400.
        """
        candidates = await self._candidate_open_turn_sessions()
        if candidates is None:
            candidates = tuple(await self._deps.store.session_ids())
        for sid in candidates:
            if sid in skip_sessions:
                continue
            try:
                if not await self._session_has_open_turns(sid):
                    self._active_turn_skips.discard(sid)
                    continue
                latest = await self._deps.ledger.get_task_by_session(sid)
                delivery: Any = (
                    TaskDeliveryOwner(latest, self._deps, None, offline=True)
                    if latest is not None
                    else _NoopDeliveryOwner()
                )
                logger.warning(
                    "Startup recovery closing orphaned open turn(s) "
                    "in session %s",
                    sid,
                )
                try:
                    await self._loop.recover(
                        sid, self._deps.store, delivery, force=True
                    )
                except RuntimeError as exc:
                    if not _is_active_turn_error(exc):
                        raise
                    # A live turn already owns this session; skip safely and
                    # let that turn (or the next sweep) settle it.
                    self._active_turn_skips.add(sid)
                    logger.warning(
                        "Skipping orphaned-turn repair for session %s: "
                        "a turn is already active",
                        sid,
                    )
                    continue
                self._active_turn_skips.discard(sid)
            except Exception:
                # A legacy/corrupt archived session must not block daemon
                # startup; pre-turn repair and the request-layer guard still
                # protect it if the user opens it again.
                logger.exception(
                    "Failed to repair orphaned open turn(s) in session %s", sid
                )

    async def _recover(self, *, resume_queued: bool) -> RecoverySummary:
        """Two-phase recovery: settle RUNNING/NEED_DECISION, then QUEUED."""
        with observe("turn.recovery_settle"):
            return await self._recover_impl(resume_queued=resume_queued)

    async def _recover_impl(self, *, resume_queued: bool) -> RecoverySummary:
        await self._deps.ledger.reap_unfinalized_ingress_claims()
        await self._deps.ledger.clear_stale_async_reply_claims()
        await self._deps.ledger.clear_stale_outbox_claims()
        initial = await self._deps.ledger.list_unfinished_tasks()
        if resume_queued:
            self._recovery_task_ids.update(
                t.task_id for t in initial if t.status == TaskStatus.QUEUED
            )
        initial_ids = {t.task_id for t in initial}
        running = [t for t in initial if t.status == TaskStatus.RUNNING]
        running, child_outcomes = await self._defer_orchestrated_children(
            running, initial_ids, online=resume_queued
        )
        outcomes = child_outcomes + [
            await self._recover_and_watch_running(
                t, attach_watchers=resume_queued, online=resume_queued
            )
            for t in running
        ]
        waiting = await self._deps.ledger.list_waiting_approval_tasks()
        outcomes.extend(
            [
                await self._recover_waiting_approval_task(
                    t, online=resume_queued
                )
                for t in waiting
                if t.task_id not in initial_ids
            ]
        )
        settled_sessions = {t.session_id for t in running} | {
            t.session_id for t in waiting
        }
        await self._recover_unclosed_sessions(settled_sessions)
        await self._deps.ledger.clear_terminal_task_grants()
        if resume_queued:
            await self._recover_unwoken_async_replies()
            await self._drain_pending_outbox()
            if await self._deps.ledger.list_pending_outbox(limit=1):
                self._kick_outbox_retry()
        await self._recover_wish_followups()
        redelivered = outcomes.count("redelivered")
        failed = outcomes.count("failed")
        resumed, orphans = await self._recover_queued(
            resume_queued=resume_queued
        )
        return RecoverySummary(redelivered, failed + orphans, resumed)

    async def recover(self) -> RecoverySummary:
        """Online startup recovery: redeliver RUNNING tasks and resume QUEUED."""
        return await self._recover(resume_queued=True)

    async def recover_offline(self) -> RecoverySummary:
        """Offline recovery: settle RUNNING and orphan consults without LLM."""
        return await self._recover(resume_queued=False)

    async def resume_interrupted(
        self, thread_key: str, *, note: str = ""
    ) -> str | None:
        """One-click atomic resume for the latest INTERRUPTED task."""
        thread = await self._deps.ledger.get_thread(thread_key)
        source = (
            thread.source if thread is not None else thread_key.split(":", 1)[0]
        )
        task = await self._deps.ledger.resume_interrupted_task(
            thread_key, note=note, source=source
        )
        if task is None:
            return None
        await self._announce_new_ingress(task, source=source)
        return task.task_id

    async def _emit_dispatch_board(
        self,
        thread_key: str,
        *,
        specialist: str = "",
        prefetched_queues: Mapping[str, Sequence[Any]] | None = None,
    ) -> None:
        """Push open dispatch tasks + card activity to one thread via SSE."""
        if self._deps.event_bus is None or not thread_key:
            return
        hidden = frozenset(
            str(key)
            for key, pack in self._deps.packs.items()
            if getattr(pack, "hidden", False)
        )
        focus = (
            await self._deps.ledger.get_focus_specialist(thread_key) or "main"
        )
        board = await build_dispatch_board(
            self._deps.ledger,
            thread_key,
            hidden_specialists=hidden,
            prefetched_queues=prefetched_queues,
            include_started_at=False,
            focus=focus,
            include_agents=True,
        )
        await self._emit_state_sync(
            thread_key=thread_key,
            task=None,
            state=StateSyncState.QUEUE_UPDATED,
            source="dispatch_board",
            detail={
                "op": "dispatch_board",
                "specialist": specialist,
                **board,
            },
        )

    async def _emit_dispatch_boards_for_specialist(
        self, specialist: str, *, extra_thread: str = ""
    ) -> None:
        """Single-flight + coalesced board push for one worker specialist."""
        spec = str(specialist)
        if self._deps.event_bus is None or spec == SpecialistId.MAIN.value:
            return
        inflight: set[str] = getattr(self, "_board_inflight", set())
        dirty: set[str] = getattr(self, "_board_dirty", set())
        extra_map: dict[str, set[str]] = getattr(self, "_board_extra", {})
        self._board_inflight = inflight
        self._board_dirty = dirty
        self._board_extra = extra_map
        if extra_thread:
            extra_map.setdefault(spec, set()).add(extra_thread)
        if spec in inflight:
            dirty.add(spec)
            return
        inflight.add(spec)
        try:
            while True:
                # Let synchronous enqueue/settle bursts coalesce into one read.
                await asyncio.sleep(0)
                dirty.discard(spec)
                extra = extra_map.pop(spec, set())
                snapshots = await self._deps.ledger.list_team_queue_snapshots(
                    [spec], limit=200
                )
                threads = set(extra)
                threads.update(
                    snap.task.thread_key for snap in snapshots.get(spec, ())
                )
                for tk in sorted(threads):
                    await self._emit_dispatch_board(
                        tk,
                        specialist=spec,
                        prefetched_queues=snapshots,
                    )
                if spec not in dirty:
                    break
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to emit dispatch board sync: %s", exc)
        finally:
            inflight.discard(spec)

    async def _emit_task_started(
        self,
        task: TaskRecord,
        *,
        dispatch: Mapping[str, Any] | None = None,
        dispatch_full: Mapping[str, Any] | None = None,
    ) -> None:
        if self._deps.event_bus is None:
            return
        limit = 2000 if task.kind == TaskKind.INGRESS else 800
        if task.kind == TaskKind.CONSULT:
            prompt_truncated = (
                len(task_prompt_preview(task, limit=limit + 2)) > limit + 1
            )
        else:
            prompt_truncated = len(task.prompt.strip()) > limit
        by = ""
        if task.parent_task_id:
            parent = await self._deps.ledger.get_task(task.parent_task_id)
            if parent is not None:
                by = str(parent.specialist)
        payload: dict[str, Any] = {
            "prompt": redact_display_text(
                task_prompt_preview(task, limit=limit)
            ),
            "prompt_truncated": prompt_truncated,
            "kind": task.kind.value,
            "sender": sender_kind(task).value,
            "sender_specialist": by,
            "queue_position": await self._queue_position(task),
            "parent_task_id": task.parent_task_id or "",
            "origin_event_id": task.origin_event_id or "",
            "origin_call_id": task.origin_call_id or "",
            "report_status": (
                task.report_status.value if task.report_status else ""
            ),
            "status": task.status.value,
            "created_at": task.created_at,
        }
        if task.kind == TaskKind.DISPATCH:
            payload["dispatch"] = (
                dict(dispatch)
                if dispatch is not None
                else dispatch_preview(
                    task.prompt,
                    mode="async" if task.async_wait else "sync",
                    truncated=prompt_truncated,
                )
            )
        if dispatch_full is not None:
            payload["dispatch_full"] = dict(dispatch_full)
        await self._deps.event_bus.emit(
            thread_key=task.thread_key,
            task_id=task.task_id,
            session_id=task.session_id,
            specialist=str(task.specialist),
            kind="task_started",
            payload=payload,
        )

    async def _emit_state_sync(
        self,
        *,
        thread_key: str,
        task: TaskRecord | None,
        state: StateSyncState,
        source: str,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        if self._deps.event_bus is None:
            return
        extra = dict(detail or {})
        specialist = str(
            extra.get("specialist") or (task.specialist if task else "")
        )
        active = await self._deps.ledger.get_active_task(thread_key)
        focus = await self._deps.ledger.get_focus_specialist(thread_key)
        bound = task if state != StateSyncState.SWITCHED else None
        await self._deps.event_bus.emit(
            thread_key=thread_key,
            task_id=bound.task_id if bound is not None else "",
            session_id=bound.session_id if bound is not None else "",
            specialist=specialist,
            kind="state_sync",
            payload={
                "state": state,
                "source": source,
                "specialist": specialist,
                "focus_specialist": focus or specialist,
                "active": (
                    active is not None
                    and active.status in TASK_EXECUTABLE_STATUSES
                ),
                **extra,
            },
        )

    async def _control_stop(self, action: ControlAction) -> dict[str, Any]:
        active = await self._deps.ledger.get_active_task(action.thread_key)
        stopped = await self._stop_unlocked(action.thread_key)
        if stopped:
            await self._emit_state_sync(
                thread_key=action.thread_key,
                task=active,
                state=StateSyncState.STOPPED,
                source=action.source,
            )
        else:
            await self._emit_state_sync(
                thread_key=action.thread_key,
                task=None,
                state=StateSyncState.NOTICE,
                source=action.source,
                detail={"text": "当前没有正在执行的任务"},
            )
        return {"ok": stopped, "action": "stop"}

    async def _control_stop_task(self, action: ControlAction) -> dict[str, Any]:
        task_id = action.target.strip()
        if not task_id:
            return {"ok": False, "action": "stop_task", "error": "missing_task_id"}
        prior, tree = await self._deps.ledger.cancel_task_tree(
            task_id, thread_key=action.thread_key, stop_reason=STOP_REASON_USER
        )
        if prior is None:
            return {
                "ok": False,
                "action": "stop_task",
                "error": "task_not_found",
                "task_id": task_id,
            }

        async def _cancel_one(task: Any) -> None:
            if task.granted_approval_scope:
                self._deps.runtime.revoke_task_grant(
                    task.session_id, task.granted_approval_scope
                )
            await self._runs.cancel_task(
                task.task_id, session_id=task.session_id
            )

        try:
            await asyncio.gather(
                *(_cancel_one(task) for task in tree),
                return_exceptions=True,
            )
        finally:
            self._runs.wake_all()
            await self._emit_state_sync(
                thread_key=action.thread_key,
                task=prior,
                state=StateSyncState.STOPPED,
                source=action.source,
            )
        for spec in {str(t.specialist) for t in tree}:
            await self._emit_dispatch_boards_for_specialist(
                spec, extra_thread=action.thread_key
            )
        return {
            "ok": True,
            "action": "stop_task",
            "task_id": task_id,
            "cancelled": len(tree),
        }

    async def _control_archive(self, action: ControlAction) -> dict[str, Any]:
        thread = await self._deps.ledger.get_thread(action.thread_key)
        archived = await self._deps.ledger.archive_thread(action.thread_key)
        if archived:
            for open_task in await self._deps.ledger.list_open_card_tasks(
                action.thread_key
            ):
                self._deps.runtime.drop_task_route(open_task.task_id)
            if thread is not None and thread.last_session_id:
                self._release_prefix(thread.last_session_id)
            await self._emit_state_sync(
                thread_key=action.thread_key,
                task=None,
                state=StateSyncState.ARCHIVED,
                source=action.source,
            )
        return {"ok": archived, "action": "archive"}

    async def _control_unarchive(self, action: ControlAction) -> dict[str, Any]:
        restored = await self._deps.ledger.unarchive_thread(action.thread_key)
        if not restored:
            return {
                "ok": False,
                "action": "unarchive",
                "error": f"thread '{action.thread_key}' not found",
            }
        await self._emit_state_sync(
            thread_key=action.thread_key,
            task=None,
            state=StateSyncState.NOTICE,
            source=action.source,
            detail={"text": "已取消归档，会话已恢复到列表"},
        )
        return {"ok": True, "action": "unarchive"}

    async def _control_steer(self, action: ControlAction) -> dict[str, Any]:
        active = await self._deps.ledger.get_active_task(action.thread_key)
        if active is None or active.status != TaskStatus.RUNNING:
            open_tasks = await self._deps.ledger.list_open_card_tasks(
                action.thread_key
            )
            running = next(
                (t for t in open_tasks if t.status == TaskStatus.RUNNING),
                None,
            )
            if running is not None:
                active = running
        if (
            active is None
            or not action.text
            or active.status not in TASK_EXECUTABLE_STATUSES
        ):
            return {"ok": False, "action": "steer"}
        steered = await self._loop.steer(active.session_id, action.text)
        if not steered and not self._runs.buffer_steer(
            active.task_id,
            input_id=f"steer:{action.source}",
            text=action.text,
        ):
            return {
                "ok": False,
                "action": "steer",
                "error": "turn_already_started",
            }
        await self._emit_state_sync(
            thread_key=action.thread_key,
            task=active,
            state=StateSyncState.STEERED,
            source=action.source,
            detail={
                "text": action.text,
                "origin_event_id": action.event_id or "",
            },
        )
        return {"ok": True, "action": "steer", "task_id": active.task_id}

    async def _resolve_decision_task(
        self, action: ControlAction
    ) -> TaskRecord | None:
        if action.approval_id not in ("", "default"):
            found = await self._deps.ledger.get_task(action.approval_id)
            if found is not None and found.thread_key == action.thread_key:
                return found
            return None
        pending = await self._deps.ledger.get_latest_need_decision_task(
            action.thread_key
        )
        if pending is not None:
            return pending
        return await self._deps.ledger.get_active_task(action.thread_key)

    async def _emit_decided(
        self, ctx: DecisionContext, *, decision: str
    ) -> None:
        await self._emit_state_sync(
            thread_key=ctx.action.thread_key,
            task=ctx.task,
            state=StateSyncState.DECIDED,
            source=ctx.action.source,
            detail={
                "approval_id": ctx.approval_id,
                "decision": decision,
                "note": ctx.note,
            },
        )

    @staticmethod
    def _decide_latch(ctx: DecisionContext) -> str:
        return (
            f"decide:{ctx.action.thread_key}:"
            f"{ctx.task.task_id}:{ctx.approval_id}"
        )

    @staticmethod
    def _caller_key(action: ControlAction) -> str:
        return action.event_id or action.idempotency_key

    async def _close_rejected_native_approval(self, task: TaskRecord) -> None:
        """Cancel pending native approval without re-running the LLM turn."""
        try:
            from nextloop.events.approval import pending_approval

            history = await self._deps.store.load_recovery(task.session_id)
            if pending_approval(history) is None:
                return
            # nextloop 1.3.1 AgentLoop.cancel only looks up self._stores,
            # which is empty after restart until run/resume/recover runs.
            had_store = task.session_id in self._loop._stores
            self._loop._stores[task.session_id] = self._deps.store
            try:
                await self._loop.cancel(task.session_id, "rejected")
            finally:
                if not had_store:
                    self._loop._stores.pop(task.session_id, None)
        except Exception:  # noqa: BLE001
            logger.warning(
                "Failed to close native approval for %s",
                task.task_id,
                exc_info=True,
            )

    async def _reject_decision(self, ctx: DecisionContext) -> dict[str, Any]:
        result, _, duplicate = await self._deps.ledger.decide_approval_task(
            thread_key=ctx.action.thread_key,
            approval_task_id=ctx.task.task_id,
            latch_event_id=self._decide_latch(ctx),
            action="decide",
            decision="reject",
            source=ctx.action.source,
            caller_event_id=self._caller_key(ctx.action),
        )
        if not result.get("ok"):
            return result
        if not duplicate:
            self._deps.runtime.drop_task_route(ctx.task.task_id)
            await self._close_rejected_native_approval(ctx.task)
            self._runs.notify_settled(ctx.task.task_id)
            self._runs.wake_all()
            if str(ctx.task.specialist) != SpecialistId.MAIN.value:
                await self._emit_dispatch_boards_for_specialist(
                    str(ctx.task.specialist),
                    extra_thread=ctx.action.thread_key,
                )
            if self.watch_runner is not None:
                await self.watch_runner.notify_human_decision(
                    ctx.action.thread_key, ctx.task.task_id
                )
            await self._emit_decided(ctx, decision="reject")
        elif self._caller_key(ctx.action):
            return {**result, "duplicate": True}
        return result

    async def _approve_decision(self, ctx: DecisionContext) -> dict[str, Any]:
        task, action = ctx.task, ctx.action
        scope = task.pending_approval_scope
        from nextloop.events.approval import pending_approval

        history = await self._deps.store.load_recovery(task.session_id)
        native_req = pending_approval(history)
        granted_scope = (
            f"native:{native_req.approval_id}"
            if native_req is not None
            else scope
        )
        (
            result,
            created,
            duplicate,
        ) = await self._deps.ledger.decide_approval_task(
            thread_key=action.thread_key,
            approval_task_id=task.task_id,
            latch_event_id=self._decide_latch(ctx),
            action="decide",
            decision=action.decision.lower(),
            source=action.source,
            caller_event_id=self._caller_key(action),
            prompt=f"[Decision from {action.source}: {ctx.note}]",
            granted_scope=granted_scope,
        )
        if not result.get("ok"):
            return result
        if duplicate:
            if self._caller_key(action):
                return {**result, "duplicate": True}
            return result
        assert created is not None
        self._deps.runtime.clear_task_route(task.task_id)
        if scope:
            self._deps.runtime.grant_approval(created.session_id, scope, uses=1)
            self._deps.runtime.bind_task_grant(created.session_id, scope)
        if self.watch_runner is not None:
            await self.watch_runner.notify_human_decision(
                action.thread_key, created.task_id
            )
        if str(created.specialist) != SpecialistId.MAIN.value:
            await self._emit_dispatch_boards_for_specialist(
                str(created.specialist), extra_thread=created.thread_key
            )
        self._spawn_runner(created)
        await self._emit_decided(ctx, decision=action.decision)
        return result

    async def _check_native_approval_expired(self, task: TaskRecord) -> bool:
        no_scope = not task.pending_approval_scope
        if task.status != TaskStatus.NEED_DECISION or not no_scope:
            return False
        if task.waiting_approval_json:
            expired = native_approval_expired_from_snapshot(
                task.waiting_approval_json
            )
            if expired is not None:
                return expired
        try:
            from nextloop.events.approval import (
                approval_expired,
                pending_approval,
            )

            events = await self._deps.store.load_recovery(task.session_id)
            req = pending_approval(events)
            return req is not None and approval_expired(req)
        except Exception:  # noqa: BLE001
            return False

    async def _decide_notice(
        self, action: ControlAction, task: TaskRecord | None, text: str
    ) -> None:
        await self._emit_state_sync(
            thread_key=action.thread_key,
            task=task,
            state=StateSyncState.NOTICE,
            source=action.source,
            detail={"text": text},
        )

    async def _expired_decision_result(
        self, action: ControlAction, active: TaskRecord | None
    ) -> dict[str, Any] | None:
        if active is None:
            return None
        if not await self._check_native_approval_expired(active):
            return None
        await self._decide_notice(
            action, active, "该审批已过期，请让分身重新发起确认"
        )
        return {"ok": False, "action": "decide", "error": "approval_expired"}

    async def _control_decide(self, action: ControlAction) -> dict[str, Any]:
        caller_key = self._caller_key(action)
        if caller_key:
            receipt = await self._deps.ledger.get_control_receipt(
                caller_key, thread_key=action.thread_key, action="decide"
            )
            if receipt is not None:
                return {**receipt, "duplicate": True}
        active = await self._resolve_decision_task(action)
        if active is not None and caller_key:
            probe = DecisionContext(task=active, action=action, note="")
            latch = self._decide_latch(probe)
            receipt = await self._deps.ledger.get_control_receipt(
                latch, thread_key=action.thread_key, action="decide"
            )
            if receipt is not None:
                return {**receipt, "duplicate": True}
        expired_res = await self._expired_decision_result(action, active)
        if expired_res is not None:
            return expired_res
        validation_error = _decision_validation_error(action, active)
        if validation_error is not None:
            settled = not validation_error.get("error") and (
                active is None or active.status != TaskStatus.NEED_DECISION
            )
            if validation_error.get("error") or settled:
                await self._decide_notice(
                    action, active, "该审批已处理或已失效，无需重复点击"
                )
            return validation_error
        assert active is not None
        decision = action.decision.lower()
        default_note = (
            "已批准，继续执行" if decision == "approve" else "已拒绝，停止执行"
        )
        note = action.text or default_note
        ctx = DecisionContext(task=active, action=action, note=note)
        if decision == "reject":
            return await self._reject_decision(ctx)
        if active.pending_approval_scope == ApprovalScope.PLAN_APPROVAL.value:
            if decision == "revise":
                return await self._revise_plan(ctx)
            return await self._approve_plan(ctx)
        return await self._approve_decision(ctx)

    async def _approve_plan(self, ctx: DecisionContext) -> dict[str, Any]:
        """Approve a plan atomically: latch, flip normal, and enqueue."""
        from nika.workspace.watch_guard import invalidate_watch_cache

        scope = ApprovalScope.PLAN_APPROVAL.value
        (
            result,
            created,
            duplicate,
        ) = await self._deps.ledger.decide_approval_task(
            thread_key=ctx.action.thread_key,
            approval_task_id=ctx.task.task_id,
            latch_event_id=self._decide_latch(ctx),
            action="decide",
            decision="approve",
            source=ctx.action.source,
            caller_event_id=self._caller_key(ctx.action),
            prompt=f"[Decision from {ctx.action.source}: {ctx.note}]",
            granted_scope=scope,
            plan_json=ctx.task.plan_json,
            switch_normal=True,
        )
        if not result.get("ok"):
            return result
        if duplicate:
            if self._caller_key(ctx.action):
                return {**result, "duplicate": True}
            return result
        assert created is not None
        self._deps.runtime.clear_task_route(ctx.task.task_id)
        self._deps.runtime.grant_approval(created.session_id, scope, uses=1)
        self._deps.runtime.bind_task_grant(created.session_id, scope)
        invalidate_plan_cache()
        invalidate_watch_cache()
        self._deps.runtime.release_session_state(created.session_id)
        record_task_plan_taint(ctx.task.task_id, False)
        record_task_plan_taint(created.task_id, False)
        self._spawn_runner(created)
        await self._deps.ledger.clear_session_plan_taint(created.session_id)
        if self.watch_runner is not None:
            await self.watch_runner.notify_human_decision(
                ctx.action.thread_key, created.task_id
            )
        if str(created.specialist) != SpecialistId.MAIN.value:
            await self._emit_dispatch_boards_for_specialist(
                str(created.specialist), extra_thread=created.thread_key
            )
        await self._emit_decided(ctx, decision="approve")
        return result

    async def _revise_plan(self, ctx: DecisionContext) -> dict[str, Any]:
        """Keep plan mode and feed the revision note back atomically."""
        note = ctx.note.strip()
        if not note:
            return {
                "ok": False,
                "action": "decide",
                "error": "revision_note_required",
            }
        (
            result,
            created,
            duplicate,
        ) = await self._deps.ledger.decide_approval_task(
            thread_key=ctx.action.thread_key,
            approval_task_id=ctx.task.task_id,
            latch_event_id=self._decide_latch(ctx),
            action="decide",
            decision="revise",
            source=ctx.action.source,
            caller_event_id=self._caller_key(ctx.action),
            prompt=f"[Plan revision requested: {note}]",
        )
        if not result.get("ok"):
            return result
        if duplicate:
            if self._caller_key(ctx.action):
                return {**result, "duplicate": True}
            return result
        assert created is not None
        self._deps.runtime.clear_task_route(ctx.task.task_id)
        if self.watch_runner is not None:
            await self.watch_runner.notify_human_decision(
                ctx.action.thread_key, created.task_id
            )
        if str(created.specialist) != SpecialistId.MAIN.value:
            await self._emit_dispatch_boards_for_specialist(
                str(created.specialist), extra_thread=created.thread_key
            )
        self._spawn_runner(created)
        await self._emit_decided(ctx, decision="revise")
        return result

    async def _control_plan(self, action: ControlAction) -> dict[str, Any]:
        """Toggle per-thread execution mode (plan <-> normal) deterministically."""
        raw = action.target.strip().lower()
        mode = "plan" if raw in ("plan", "on", "1", "true") else "normal"
        await self._deps.ledger.set_thread_execution_mode(
            action.thread_key, mode
        )
        invalidate_plan_cache()
        active = await self._deps.ledger.get_latest_card_agent(
            action.thread_key, "main"
        )
        if active is None:
            active = await self._deps.ledger.get_active_task(action.thread_key)
        if active is not None:
            self._deps.runtime.release_session_state(active.session_id)
            record_task_plan_taint(active.task_id, mode == "plan")
            if mode == "normal":
                await self._deps.ledger.clear_session_plan_taint(
                    active.session_id
                )
        await self._emit_state_sync(
            thread_key=action.thread_key,
            task=None,
            state=StateSyncState.NOTICE,
            source=action.source,
            detail={
                "execution_mode": mode,
                "text": (
                    "已切换到计划模式（只读规划，批准后开始执行）"
                    if mode == "plan"
                    else "已切换到执行模式"
                ),
            },
        )
        return {"ok": True, "action": "plan", "execution_mode": mode}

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

    async def _control_switch(self, action: ControlAction) -> dict[str, Any]:
        target = action.target.strip()
        pack = _lookup_pack(self._deps.packs, target) if target else None
        if pack is None or pack.hidden:
            return {
                "ok": False,
                "action": "switch",
                "error": f"unknown specialist '{target}'",
            }
        updated = await self._deps.ledger.set_focus_specialist(
            action.thread_key, target
        )
        if not updated:
            return {
                "ok": False,
                "action": "switch",
                "error": f"thread '{action.thread_key}' not found",
            }
        await self._emit_state_sync(
            thread_key=action.thread_key,
            task=None,
            state=StateSyncState.SWITCHED,
            source=action.source,
            detail={"specialist": target},
        )
        return {"ok": True, "action": "switch", "specialist": target}

    async def _control_switch_model(
        self, action: ControlAction
    ) -> dict[str, Any]:
        from nika.core.progress import specialist_label

        router = self._deps.provider
        if not hasattr(router, "for_specialist"):
            return {"ok": False, "error": "model routing unavailable"}
        role = action.text.strip() or (
            await self._deps.ledger.get_focus_specialist(action.thread_key)
            or "main"
        )
        try:
            info = router.for_specialist(role, "fast").switch_model(
                action.target
            )
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        text = (
            f"🧠 已把 {specialist_label(role)} 的模型切到 `{info['model']}`"
            f"（{info['model_id']}），下一轮生效。"
        )
        await self._emit_state_sync(
            thread_key=action.thread_key,
            task=None,
            state=StateSyncState.NOTICE,
            source=action.source,
            detail={"specialist": role, "text": text},
        )
        return {"ok": True, "action": "switch_model", **info}

    async def _control_compact(self, action: ControlAction) -> dict[str, Any]:
        from nika.core.progress import specialist_label

        from .compact_ops import compact_for_action

        res = await compact_for_action(self, action)
        role = str(res.get("specialist") or "main")
        detail: dict[str, Any] = {"specialist": role, "transient": True}
        if res.get("ok"):
            before = int(res.get("before_tokens") or 0) / 1000
            after = int(res.get("after_tokens") or 0) / 1000
            count = int(res.get("compactions") or 1)
            detail["text"] = (
                f"🗜️ 已整理 {specialist_label(role)} 上下文 ×{count}"
                f"（{before:.1f}k → {after:.1f}k tokens）"
            )
            ctx = res.get("context")
            if isinstance(ctx, dict):
                detail["context"] = ctx
        else:
            detail["text"] = str(res.get("error") or "整理上下文失败")
        await self._emit_state_sync(
            thread_key=action.thread_key,
            task=None,
            state=StateSyncState.NOTICE,
            source=action.source,
            detail=detail,
        )
        return res

    async def _control_clear(self, action: ControlAction) -> dict[str, Any]:
        from nika.core.progress import specialist_label

        from .clear_ops import clear_for_session

        res = await clear_for_session(
            self, thread_key=action.thread_key, specialist=action.target
        )
        role = str(res.get("specialist") or "main")
        detail: dict[str, Any] = {"specialist": role}
        if res.get("ok"):
            before = int(res.get("before_tokens") or 0) / 1000
            after = int(res.get("after_tokens") or 0) / 1000
            detail["text"] = (
                f"🧹 已清空 {specialist_label(role)} 上下文"
                f"（{before:.1f}k → {after:.1f}k tokens）"
            )
            ctx = res.get("context")
            if isinstance(ctx, dict):
                detail["context"] = ctx
        else:
            detail["text"] = str(res.get("error") or "清空上下文失败")
        await self._emit_state_sync(
            thread_key=action.thread_key,
            task=None,
            state=StateSyncState.NOTICE,
            source=action.source,
            detail=detail,
        )
        return res

    async def _control_resume(self, action: ControlAction) -> dict[str, Any]:
        tid = await self.resume_interrupted(action.thread_key, note=action.text)
        if tid is None:
            await self._emit_state_sync(
                thread_key=action.thread_key,
                task=None,
                state=StateSyncState.NOTICE,
                source=action.source,
                detail={"text": "当前话题没有可续跑的中断任务"},
            )
            return {"ok": False, "action": "resume"}
        task = await self._deps.ledger.get_task(tid)
        await self._emit_state_sync(
            thread_key=action.thread_key,
            task=task,
            state=StateSyncState.RESUMED,
            source=action.source,
        )
        return {"ok": True, "action": "resume", "task_id": tid}

    async def _control_retry(self, action: ControlAction) -> dict[str, Any]:
        failed = await self._deps.ledger.get_latest_failed_task(
            action.thread_key
        )
        if failed is None:
            await self._emit_state_sync(
                thread_key=action.thread_key,
                task=None,
                state=StateSyncState.NOTICE,
                source=action.source,
                detail={"text": "当前话题没有可重试的失败任务"},
            )
            return {"ok": False, "action": "retry"}
        thread = await self._deps.ledger.get_thread(action.thread_key)
        outcome = await self._ingest(
            IngressEnvelope(
                event_id=f"retry:{failed.task_id}",
                source=thread.source if thread is not None else action.source,
                thread_key=action.thread_key,
                prompt=failed.prompt,
                reply_target=failed.reply_target
                or ReplyTarget(ReplyKind.WEB_ONLY),
                requested_specialist=str(failed.specialist),
                requested_workspace=(
                    thread.workspace if thread is not None else None
                ),
                requested_device=(
                    thread.device if thread is not None else None
                ),
                send_mode="queue",
            ),
            grant_scope=None,
        )
        result: dict[str, Any] = {
            "ok": True,
            "action": "retry",
            "task_id": outcome.task_id,
        }
        if outcome.duplicate:
            result["duplicate"] = True
        return result

    async def _resolve_queued_scope(
        self, action: ControlAction
    ) -> tuple[str, str]:
        """Resolve (specialist, error) for a thread-scoped queue mutation."""
        specialist = action.specialist.strip()
        if specialist:
            return specialist, ""
        if not action.target:
            return "", "not_queued"
        task = await self._deps.ledger.get_task(action.target)
        if task is None or task.thread_key != action.thread_key:
            return "", "not_queued"
        return str(task.specialist), ""

    async def _emit_queue_updated(
        self, action: ControlAction, specialist: str, **detail: Any
    ) -> None:
        await self._emit_state_sync(
            thread_key=action.thread_key,
            task=None,
            state=StateSyncState.QUEUE_UPDATED,
            source=action.source,
            detail={"specialist": specialist, **detail},
        )

    async def _control_queue_edit(
        self, action: ControlAction
    ) -> dict[str, Any]:
        text = action.text.strip()
        if not text or len(text.encode("utf-8")) > 32 * 1024:
            return {
                "ok": False,
                "action": "queue_edit",
                "error": "invalid_prompt",
            }
        spec, err = await self._resolve_queued_scope(action)
        if err or not action.target:
            return {
                "ok": False,
                "action": "queue_edit",
                "error": err or "not_queued",
            }
        updated = await self._deps.ledger.update_queued_prompt(
            action.target,
            thread_key=action.thread_key,
            specialist=spec,
            prompt=text,
        )
        if not updated:
            return {
                "ok": False,
                "action": "queue_edit",
                "error": "already_started",
            }
        await self._emit_queue_updated(
            action, spec, op="edited", task_id=action.target
        )
        return {"ok": True, "action": "queue_edit", "task_id": action.target}

    async def _control_queue_delete(
        self, action: ControlAction
    ) -> dict[str, Any]:
        spec, err = await self._resolve_queued_scope(action)
        if err or not action.target:
            return {
                "ok": False,
                "action": "queue_delete",
                "error": err or "not_queued",
            }
        retired = await self._deps.ledger.supersede_queued_ingress(
            action.target,
            thread_key=action.thread_key,
            specialist=spec,
            marker=QUEUE_DELETED_MARKER,
        )
        if retired is None:
            return {
                "ok": False,
                "action": "queue_delete",
                "error": "already_started",
            }
        self._deps.runtime.drop_task_route(retired.task_id)
        if retired.granted_approval_scope:
            self._deps.runtime.revoke_task_grant(
                retired.session_id, retired.granted_approval_scope
            )
        self._runs.notify_settled(retired.task_id)
        await self._emit_queue_updated(
            action, spec, op="deleted", task_id=retired.task_id
        )
        return {
            "ok": True,
            "action": "queue_delete",
            "task_id": retired.task_id,
        }

    async def _try_deliver_queue_steer(
        self, active: TaskRecord, queued: TaskRecord
    ) -> bool:
        tagged = f"{USER_STEER_PREFIX}\n{queued.prompt}"
        input_id = f"queue_steer:{queued.task_id}"
        if await self._loop.steer(active.session_id, tagged, input_id=input_id):
            return True
        if await self._await_loop_activation_steer(active, tagged, input_id):
            return True
        return self._runs.buffer_steer(
            active.task_id, input_id=input_id, text=tagged
        )

    async def _session_busy(self, thread_key: str, spec: str) -> bool:
        if spec in (SpecialistId.MAIN.value, WISH_SPECIALIST):
            active = await self._deps.ledger.get_active_task(thread_key)
            return active is not None and active.status == TaskStatus.RUNNING
        running = await self._deps.ledger.get_running_specialist_task(
            thread_key, spec
        )
        return running is not None

    async def _promote_queued_now(
        self, action: ControlAction, queued: TaskRecord
    ) -> dict[str, Any]:
        spec = str(queued.specialist)
        session_busy = await self._session_busy(action.thread_key, spec)
        position = await self._queue_position(queued)
        waiting = session_busy or position > 1
        # Waking an idle session while `queued` sits behind earlier rows
        # would make RunQueue start the head row as a side effect of
        # steering #2. Only start the runner when this row is at the head,
        # or when the session is already busy (runner drains FIFO after).
        if session_busy or position <= 1:
            self._runs.ensure_task(queued)
            self._runs.wake_all()
        await self._emit_queue_updated(
            action,
            spec,
            op="queued" if waiting else "promoted",
            task_id=queued.task_id,
        )
        if waiting:
            res: dict[str, Any] = {
                "ok": True,
                "action": "queue_steer",
                "task_id": queued.task_id,
                "promoted": False,
                "reason": "session_busy" if session_busy else "queued",
            }
            if position > 1:
                res["position"] = position
            return res
        return {
            "ok": True,
            "action": "queue_steer",
            "task_id": queued.task_id,
            "promoted": True,
        }

    async def _rollback_claimed_steer(
        self, action: ControlAction, claimed: TaskRecord
    ) -> TaskRecord | None:
        restored = await self._deps.ledger.restore_queued_ingress(
            claimed.task_id,
            thread_key=action.thread_key,
            specialist=str(claimed.specialist),
            marker=QUEUE_STEERED_MARKER,
            granted_approval_scope=claimed.granted_approval_scope,
        )
        if restored is not None:
            await self._emit_queue_updated(
                action,
                str(claimed.specialist),
                op="restored",
                task_id=restored.task_id,
            )
        return restored

    async def _control_queue_steer(
        self, action: ControlAction
    ) -> dict[str, Any]:
        spec, err = await self._resolve_queued_scope(action)
        if err or not action.target:
            return {
                "ok": False,
                "action": "queue_steer",
                "error": err or "not_queued",
            }
        queued = await self._deps.ledger.get_task(action.target)
        if (
            queued is None
            or queued.thread_key != action.thread_key
            or str(queued.specialist) != spec
            or queued.kind != TaskKind.INGRESS
            or queued.status != TaskStatus.QUEUED
        ):
            return {
                "ok": False,
                "action": "queue_steer",
                "error": "already_started",
            }
        if await self._deps.ledger.has_pending_decision(
            action.thread_key, spec, exclude_task_id=queued.task_id
        ):
            return {
                "ok": False,
                "action": "queue_steer",
                "error": "awaiting_decision",
            }
        active = await self._deps.ledger.get_running_specialist_task(
            action.thread_key, spec
        )
        if active is None or active.task_id == queued.task_id:
            return await self._promote_queued_now(action, queued)
        # Claim via atomic CAS BEFORE injecting steer so RunQueue can never
        # start the queued row concurrently if the active turn settles now.
        claimed = await self._deps.ledger.supersede_queued_ingress(
            queued.task_id,
            thread_key=action.thread_key,
            specialist=spec,
            marker=QUEUE_STEERED_MARKER,
        )
        if claimed is None:
            return {
                "ok": False,
                "action": "queue_steer",
                "error": "already_started",
            }
        delivered = await self._try_deliver_queue_steer(active, claimed)
        if not delivered:
            still = await self._deps.ledger.get_task(active.task_id)
            restored = await self._rollback_claimed_steer(action, claimed)
            if restored is None:
                return {
                    "ok": False,
                    "action": "queue_steer",
                    "error": "already_started",
                }
            if still is None or still.status != TaskStatus.RUNNING:
                return await self._promote_queued_now(action, restored)
            self._runs.ensure_task(restored)
            return {
                "ok": False,
                "action": "queue_steer",
                "error": "turn_busy",
            }
        self._deps.runtime.drop_task_route(claimed.task_id)
        if claimed.granted_approval_scope:
            self._deps.runtime.revoke_task_grant(
                claimed.session_id, claimed.granted_approval_scope
            )
        self._runs.notify_settled(claimed.task_id)
        await self._emit_state_sync(
            thread_key=action.thread_key,
            task=active,
            state=StateSyncState.STEERED,
            source=action.source,
            detail={
                "text": redact_display_text(claimed.prompt),
                "origin_event_id": claimed.origin_event_id
                or action.event_id
                or "",
            },
        )
        await self._emit_queue_updated(
            action,
            spec,
            op="steered",
            task_id=claimed.task_id,
            into_task_id=active.task_id,
        )
        return {
            "ok": True,
            "action": "queue_steer",
            "task_id": active.task_id,
            "steered_task_id": claimed.task_id,
        }

    async def apply_control(self, action: ControlAction) -> dict[str, Any]:
        """Execute a unified ControlAction and broadcast state_sync."""
        caller_key = self._caller_key(action)
        if caller_key and action.action != ControlActionKind.DECIDE:
            receipt = await self._deps.ledger.get_control_receipt(
                caller_key,
                thread_key=action.thread_key,
                action=action.action.value,
            )
            if receipt is not None:
                return {**receipt, "duplicate": True}
        if action.action == ControlActionKind.COMPACT:
            res = await self._control_compact(action)
        elif action.action == ControlActionKind.CLEAR:
            res = await self._control_clear(action)
        else:
            handlers = {
                ControlActionKind.STOP: self._control_stop,
                ControlActionKind.STOP_TASK: self._control_stop_task,
                ControlActionKind.ARCHIVE: self._control_archive,
                ControlActionKind.UNARCHIVE: self._control_unarchive,
                ControlActionKind.STEER: self._control_steer,
                ControlActionKind.DECIDE: self._control_decide,
                ControlActionKind.SEND: self._control_send,
                ControlActionKind.SWITCH: self._control_switch,
                ControlActionKind.SWITCH_MODEL: self._control_switch_model,
                ControlActionKind.RESUME: self._control_resume,
                ControlActionKind.RETRY: self._control_retry,
                ControlActionKind.PLAN: self._control_plan,
                ControlActionKind.QUEUE_EDIT: self._control_queue_edit,
                ControlActionKind.QUEUE_DELETE: self._control_queue_delete,
                ControlActionKind.QUEUE_STEER: self._control_queue_steer,
            }
            lock = self._control_locks.setdefault(
                action.thread_key, asyncio.Lock()
            )
            async with lock:
                if caller_key and action.action != ControlActionKind.DECIDE:
                    receipt = await self._deps.ledger.get_control_receipt(
                        caller_key,
                        thread_key=action.thread_key,
                        action=action.action.value,
                    )
                    if receipt is not None:
                        return {**receipt, "duplicate": True}
                res = await handlers[action.action](action)
        if (
            caller_key
            and action.action != ControlActionKind.DECIDE
            and res.get("ok")
        ):
            await self._deps.ledger.record_control_receipt(
                caller_key,
                action=action.action.value,
                thread_key=action.thread_key,
                task_id=str(res.get("task_id") or ""),
                result=res,
            )
        return res

    async def stop(self, thread_key: str) -> bool:
        """Cancel all open specialist tasks and descendants on the card."""
        lock = self._control_locks.setdefault(thread_key, asyncio.Lock())
        async with lock:
            return await self._stop_unlocked(thread_key)

    async def _stop_unlocked(self, thread_key: str) -> bool:
        from .compact_ops import cancel_compact_for_session

        cancelled = await self._deps.ledger.cancel_open_card_tasks_detailed(
            thread_key, stop_reason=STOP_REASON_USER
        )
        cancelled_compact = False
        for agent in await self._deps.ledger.get_card_agents(thread_key):
            if agent.session_id and cancel_compact_for_session(
                agent.session_id
            ):
                cancelled_compact = True
        if not cancelled:
            return cancelled_compact
        for task in cancelled:
            self._deps.runtime.drop_task_route(task.task_id)
            if task.granted_approval_scope:
                self._deps.runtime.revoke_task_grant(
                    task.session_id, task.granted_approval_scope
                )
            await self._runs.cancel_task(
                task.task_id, session_id=task.session_id
            )
        self._runs.wake_all()
        for spec in {str(t.specialist) for t in cancelled}:
            await self._emit_dispatch_boards_for_specialist(
                spec, extra_thread=thread_key
            )
        return True

    async def drain(self) -> None:
        """Await all spawned runners, then surface unexpected failures."""
        await self._runs.drain()

    async def close(self) -> None:
        """Cancel and await all background runners during shutdown."""
        self._closing = True
        if self._search_index_task is not None:
            self._search_index_task.cancel()
            await asyncio.gather(
                self._search_index_task, return_exceptions=True
            )
            self._search_index_task = None
        if self._outbox_retry_task is not None:
            self._outbox_retry_task.cancel()
            await asyncio.gather(
                self._outbox_retry_task, return_exceptions=True
            )
            self._outbox_retry_task = None
        if self._wake_retry_task is not None:
            self._wake_retry_task.cancel()
            await asyncio.gather(self._wake_retry_task, return_exceptions=True)
            self._wake_retry_task = None
        await self._btw_runner.close()
        await self._runs.close()
        old_wish = self._wish_provider
        self._retire_wish_provider()
        if self._wish_close_tasks:
            await asyncio.gather(
                *tuple(self._wish_close_tasks), return_exceptions=True
            )
        elif old_wish is not None:
            close_fn = getattr(old_wish, "close_overlays", None)
            if callable(close_fn):
                await close_fn()
        sessions = self._live_prefix_sessions.union(
            self._completed_prefix_sessions
        )
        for session_id in sessions:
            self._release_prefix(session_id)


def _strict_int(value: object, fallback: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return fallback
    return value
