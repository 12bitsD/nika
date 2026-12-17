"""Idle-only manual `/compact` with read-only summary and atomic commit.

Spec / Ownership:
- Never runs under `scheduler._control_locks[thread_key]`; a per-session
  non-blocking lock rejects concurrent `/compact` calls.
- Preflight validates archived/busy/approval/pending-input/repair/tool-pairing
  invariants with zero writes.
- Summary generation is read-only; the closing maintenance turn (TURN_START,
  STEP_START, ASSISTANT_ATTEMPT*, COMPACTION(EPOCH), STEP_END, TURN_END) is
  committed in one `attach_writer_with_check` transaction guarded by seq.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from nextloop import (
    CandidateRequest,
    Event,
    EventType,
    InvariantViolation,
    Message,
    NewEvent,
    SurfaceOp,
    ToolSpec,
)
from nextloop.adapters.capabilities import attach_writer_with_check
from nextloop.events.approval import pending_approval
from nextloop.events.pending import pending_inputs
from nextloop.events.project import (
    _require_paired_tool_intents,
    compaction_events,
    compaction_message,
    latest_ledger,
    make_compaction_request,
    parse_compaction_output,
    project_events,
    valid_compaction,
)
from nextloop.events.repair import repair_events
from nextloop.execute.model import ModelCaller

from nika.contracts import TaskStatus
from nika.core.compaction_v2 import (
    COMPACTION_V2_PROFILE,
    CompactionRunResult,
    count_ledger_items,
    request_token_estimate,
    resolve_compaction_profile,
    run_compaction_v2,
    storage_ledger,
    surface_token_estimate,
    usage_dict,
)
from nika.core.context_meter import (
    CONTEXT_METERS,
    DEFAULT_OVERHEAD_BYTES,
    message_wire_bytes,
)

if TYPE_CHECKING:
    from nika.contracts import ControlAction, TaskStatus

    from .scheduler import NikaScheduler

MIN_COMPACT_SURFACE_BYTES = 4_096

COMPACT_ERROR_TEXT: dict[str, str] = {
    "thread_not_found": "当前会话不存在",
    "archived": "会话已归档，请先取消归档再整理上下文",
    "unknown_specialist": "未知分身，无法整理上下文",
    "empty_session": "当前分身还没有可整理的上下文",
    "session_busy": "分身正在运行，请等本轮结束或先停止再 /compact",
    "cancelled": "已取消整理上下文，已保留原文",
    "approval_pending": "有待拍板的工具调用，请先批准或拒绝",
    "pending_inputs": "有尚未处理的消息，请等本轮开始后再整理",
    "interrupted_turn": "上次执行意外中断，请先续跑或发一条消息恢复后再整理",
    "unresolved_tools": "有未完成的工具调用，请先续跑恢复后再整理",
    "context_too_small": "上下文还很短，无需整理",
    "maintenance_in_progress": "正在整理或清空上下文，请稍候",
    "not_shrinking": "整理失败：摘要为空或未能缩短上下文，已保留原文",
    "provider_error": "整理失败：模型调用出错，已保留原文",
    "gate_failed": "整理失败：压缩输出未通过完整性校验（截断或缺少关键约束/在途句柄），已保留原文",
    "concurrent_update": "会话已有新进展，已取消本次整理",
}

_MAINTENANCE_LOCKS: dict[str, asyncio.Lock] = {}
_COMPACT_CANCELS: dict[str, asyncio.Event] = {}
_SUBSTANTIVE_TYPES = frozenset(
    {
        EventType.USER_MESSAGE,
        EventType.ASSISTANT_MESSAGE,
        EventType.TOOL_RESULT,
        EventType.RECONCILIATION_RESULT,
    }
)


def _fail(
    code: str, *, specialist: str = "", **extra: Any
) -> dict[str, Any]:
    return {
        "ok": False,
        "action": "compact",
        "code": code,
        "specialist": specialist,
        "error": COMPACT_ERROR_TEXT[code],
        **extra,
    }


def surface_message_bytes(surface: Sequence[Event]) -> int:
    total = 0
    for event in surface:
        if event.event_type == EventType.COMPACTION:
            content = compaction_message(event.payload).content
            total += 96 + len(content.encode("utf-8"))
        elif event.event_type in _SUBSTANTIVE_TYPES:
            msg = event.payload.get("message")
            if isinstance(msg, dict):
                total += message_wire_bytes(msg)
    return total


def preflight_compact_surface(
    surface: Sequence[Event],
    history: Sequence[Event],
) -> str | None:
    """Return the first failing invariant code, or None when safe."""
    has_content = any(
        e.event_type in _SUBSTANTIVE_TYPES
        or (
            e.event_type == EventType.COMPACTION
            and str(e.payload.get("summary") or "").strip()
        )
        for e in surface
    )
    if not has_content:
        return "empty_session"
    if pending_approval(history) is not None:
        return "approval_pending"
    if pending_inputs(history):
        return "pending_inputs"
    if repair_events(history).interrupted_turns:
        return "interrupted_turn"
    try:
        _require_paired_tool_intents(surface)
    except (InvariantViolation, KeyError, TypeError, ValueError):
        return "unresolved_tools"
    if surface_message_bytes(surface) < MIN_COMPACT_SURFACE_BYTES:
        return "context_too_small"
    return None


async def _never_steer() -> bool:
    return False


def maintenance_lock_for(session_id: str) -> asyncio.Lock:
    """Resident per-session lock shared by /compact, /clear, and turn startup.

    One small lock per resident session (~64B), never evicted so no waiter can
    ever be stranded on an orphaned lock object.
    """
    return _MAINTENANCE_LOCKS.setdefault(session_id, asyncio.Lock())


async def wait_maintenance_idle(session_id: str) -> None:
    """Wait for any in-flight /compact or /clear on session_id to finish."""
    lock = maintenance_lock_for(session_id)
    if lock.locked():
        async with lock:
            pass


def cancel_compact_for_session(session_id: str) -> bool:
    """Signal an in-flight manual compaction for session_id to abort."""
    ev = _COMPACT_CANCELS.get(session_id)
    if ev is None:
        return False
    ev.set()
    return True


def _resident_tool_specs(
    scheduler: NikaScheduler,
    *,
    sid: str,
    specialist: str,
    pack: Any,
    page_bytes: int,
    planning: bool = False,
) -> tuple[ToolSpec, ...] | None:
    """Build a transient presented catalog without mutating session caches."""
    deps = scheduler._deps
    present_fn = getattr(deps.runtime, "present_for_session", None)
    effective_fn = getattr(deps.runtime, "effective_tools", None)
    if not callable(present_fn) or not callable(effective_fn):
        return None
    from nextloop import CompositeToolRuntime, ToolRegistry
    from nextloop.execute.result_read import with_result_reads

    from nika.contracts import SessionIdentity, TaskKind, parse_specialist
    from nika.core.tools import ScopedToolRuntime
    from nika.skills.skill_admin import safe_skill_view
    from nika.workspace.plan_mode import PLAN_BLOCKED_TOOLS

    identity = deps.runtime.get_identity(sid)
    if identity is None:
        identity = SessionIdentity(
            session_id=sid,
            task_id=sid,
            specialist=parse_specialist(specialist),
            kind=TaskKind.INGRESS,
            depth=0,
        )
    configured = (deps.specialist_tools or {}).get(specialist)
    allowed = (
        frozenset(
            t
            for t in configured
            if t in {s.name for s in deps.runtime.catalog()}
        )
        if configured
        else pack.tools
    )
    if planning:
        allowed = frozenset(
            t for t in allowed if t not in PLAN_BLOCKED_TOOLS
        ) | {"submit_plan"}
    visible = effective_fn(identity, allowed)
    scoped: Any = ScopedToolRuntime(
        deps.runtime, identity, allowed, visible_names=visible
    )
    if pack.skill_registry is not None:
        from .scheduler import SKILL_VIEW_SPEC

        skill_reg = ToolRegistry()
        skill_reg.register(
            SKILL_VIEW_SPEC,
            safe_skill_view(
                pack.skill_registry, allowed_roots=deps.skill_roots
            ),
        )
        scoped = CompositeToolRuntime([scoped, skill_reg])
    wrapped = with_result_reads(scoped, deps.store, page_bytes)
    outer = deps.runtime.wrap_outermost(wrapped, identity)
    presented = present_fn(outer, identity, deps.tool_disclosure or "auto")
    return tuple(presented.catalog())



def _compact_overhead_bytes(
    system_prompt: str,
    bootstrap: Sequence[Message],
    tool_specs: tuple[ToolSpec, ...] | None,
) -> int:
    if tool_specs is None:
        return DEFAULT_OVERHEAD_BYTES
    size = len(system_prompt.encode("utf-8"))
    size += sum(
        96 + len(m.content.encode("utf-8")) for m in bootstrap
    )
    for spec in tool_specs:
        desc = spec.description or ""
        size += 96 + len(spec.name.encode("utf-8")) + len(desc.encode("utf-8"))
        size += len(
            json.dumps(spec.parameters, ensure_ascii=False).encode("utf-8")
        )
    return size


async def _busy_code(
    scheduler: NikaScheduler, thread_key: str, sid: str
) -> str | None:
    thread = await scheduler._deps.ledger.get_thread(thread_key)
    if thread is None:
        return "thread_not_found"
    if thread.archived_at:
        return "archived"
    if thread.active_task_id or sid in scheduler._bridges:
        return "session_busy"
    if await _session_has_open_task(scheduler, thread_key, sid):
        return "session_busy"
    return None


async def _session_has_open_task(
    scheduler: NikaScheduler, thread_key: str, session_id: str
) -> bool:
    ledger = scheduler._deps.ledger
    active = await ledger.get_active_session_task(session_id)
    if active is not None:
        return True
    open_tasks = await ledger.list_open_card_tasks(thread_key)
    return any(t.session_id == session_id for t in open_tasks)


async def _call_compact_with_cancel(
    provider: Any,
    loop_cfg: Any,
    projection: Any,
    cancel_ev: asyncio.Event,
    *,
    prior_ledger: str | None = None,
) -> Any | None:
    caller = ModelCaller(
        provider, loop_cfg, has_steer=_never_steer, preview=None
    )
    call_task = asyncio.create_task(
        caller.call(
            make_compaction_request(
                projection, loop_cfg, prior_ledger=prior_ledger
            ),
            cancel_ev,
            purpose="compaction",
        )
    )
    cancel_task = asyncio.create_task(cancel_ev.wait())
    try:
        done, _pending = await asyncio.wait(
            (call_task, cancel_task),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if call_task in done:
            return call_task.result()
        call_task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await call_task
        return None
    finally:
        cancel_task.cancel()



def make_alive_task_filter(
    ledger: Any,
) -> Callable[[Sequence[str]], Awaitable[set[str]]]:
    """Drop peer task_ids whose TaskRecord is already terminal (done/failed/interrupted)."""
    terminal = {TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.INTERRUPTED}

    async def _alive(tids: Sequence[str]) -> set[str]:
        out: set[str] = set()
        for tid in tids:
            try:
                rec = await ledger.get_task(tid) if ledger is not None else None
            except Exception:  # noqa: BLE001
                out.add(tid)
                continue
            if rec is None or rec.status not in terminal:
                out.add(tid)
        return out

    return _alive

async def _call_v2_with_cancel(
    provider: Any,
    surface: Sequence[Event],
    loop_cfg: Any,
    cancel_ev: asyncio.Event,
    *,
    sid: str,
    turn: int,
    prior_ledger: str | None,
    ledger: Any = None,
) -> CompactionRunResult | None:
    caller = ModelCaller(
        provider, loop_cfg, has_steer=_never_steer, preview=None
    )
    call_task = asyncio.create_task(
        run_compaction_v2(
            caller,
            surface,
            loop_cfg,
            session_id=sid,
            turn=turn,
            prior_ledger=prior_ledger,
            cancel=cancel_ev,
            alive_task_ids=make_alive_task_filter(ledger),
        )
    )
    cancel_task = asyncio.create_task(cancel_ev.wait())
    try:
        done, _pending = await asyncio.wait(
            (call_task, cancel_task),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if call_task in done:
            return call_task.result()
        call_task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await call_task
        return None
    finally:
        cancel_task.cancel()


def _prev_compaction_seq(surface: Sequence[Event]) -> int | None:
    for ev in reversed(surface):
        if (
            ev.event_type == EventType.COMPACTION
            and ev.surface_op == SurfaceOp.EPOCH
        ):
            return ev.seq
    return None


def _v2_failure_telemetry(
    outcome: CompactionRunResult, profile: str
) -> dict[str, Any]:
    return {
        "trigger": "manual",
        "profile": profile,
        "pre_tokens": outcome.pre_tokens,
        "post_tokens": outcome.pre_tokens,
        "compression_ratio": 0.0,
        "usage": outcome.usage,
        "duration_ms": outcome.duration_ms,
        "finish_reason": outcome.finish_reason,
        "retry_count": outcome.retry_count,
        "ledger_item_count": 0,
        "open_handles": {"task_ids": [], "job_ids": []},
        "prev_compaction_seq": outcome.prev_compaction_seq,
        "detail": outcome.error,
    }


async def _execute_compact(
    scheduler: NikaScheduler, *, thread_key: str, specialist: str, sid: str
) -> dict[str, Any]:
    deps = scheduler._deps
    store = deps.store
    busy = await _busy_code(scheduler, thread_key, sid)
    if busy is not None:
        return _fail(busy, specialist=specialist)
    surface = tuple(await store.load_surface(sid))
    history = tuple(await store.load_recovery(sid))
    code = preflight_compact_surface(surface, history)
    if code is not None:
        return _fail(code, specialist=specialist)

    from .scheduler import _lookup_pack, _with_provider_context_window

    pack = _lookup_pack(deps.packs, specialist) or _lookup_pack(
        deps.packs, "main"
    )
    if pack is None:
        return _fail("unknown_specialist", specialist=specialist)
    provider = (
        deps.provider_resolver(specialist)
        if deps.provider_resolver is not None
        else deps.provider
    )
    frozen_sys = scheduler._prefixes.assemble(
        session_id=sid,
        base_system_prompt=pack.loop_config.system_prompt,
    )
    loop_cfg = _with_provider_context_window(
        replace(pack.loop_config, system_prompt=frozen_sys), provider
    )
    mode = await deps.ledger.get_thread_execution_mode(thread_key)
    tool_specs = _resident_tool_specs(
        scheduler,
        sid=sid,
        specialist=specialist,
        pack=pack,
        page_bytes=loop_cfg.tool_result_bytes,
        planning=mode == "plan",
    )
    from nika.core.tool_provenance import TOOL_PROVENANCE

    TOOL_PROVENANCE.set_bootstrap(sid, loop_cfg.bootstrap_messages)
    preflight_seq = history[-1].seq if history else 0
    turn = (history[-1].turn if history else 0) + 1
    projection = project_events(
        surface,
        session_id=sid,
        turn=turn,
        step=1,
        config=loop_cfg,
        tools=tool_specs or (),
    )

    from nika.models.models import USAGE_CONTEXT, USAGE_LINEAGE

    profile = resolve_compaction_profile()
    prev_compaction_seq = _prev_compaction_seq(surface)
    cancel_ev = _COMPACT_CANCELS.get(sid) or asyncio.Event()
    lineage = USAGE_LINEAGE.set((thread_key, "", ""))
    context_tok = USAGE_CONTEXT.set(
        {"session_id": sid, "purpose": "compact"}
    )
    prior_ledger = (
        latest_ledger(surface)
        if loop_cfg.compaction_ledger_enabled
        else None
    )
    v2_outcome: CompactionRunResult | None = None
    result: Any = None
    started = time.monotonic()
    try:
        if profile == COMPACTION_V2_PROFILE:
            v2_outcome = await _call_v2_with_cancel(
                provider,
                surface,
                loop_cfg,
                cancel_ev,
                sid=sid,
                turn=turn,
                prior_ledger=prior_ledger,
                ledger=scheduler._deps.ledger,
            )
        else:
            result = await _call_compact_with_cancel(
                provider,
                loop_cfg,
                projection,
                cancel_ev,
                prior_ledger=prior_ledger,
            )
    except Exception:  # noqa: BLE001
        return _fail("provider_error", specialist=specialist)
    finally:
        USAGE_CONTEXT.reset(context_tok)
        USAGE_LINEAGE.reset(lineage)
    wall_duration_ms = round((time.monotonic() - started) * 1000, 3)

    if profile == COMPACTION_V2_PROFILE:
        if v2_outcome is None or cancel_ev.is_set():
            return _fail("cancelled", specialist=specialist)
        if not v2_outcome.ok:
            code = (
                "gate_failed"
                if v2_outcome.gate.issues
                else "provider_error"
            )
            return _fail(
                code,
                specialist=specialist,
                **_v2_failure_telemetry(v2_outcome, profile),
            )
        summary = v2_outcome.summary
        ledger: str | None = storage_ledger(v2_outcome.ledger)
        attempt_events = v2_outcome.attempt_events
    else:
        if result is None or result.cancelled or cancel_ev.is_set():
            return _fail("cancelled", specialist=specialist)
        if result.error is not None or result.response is None:
            return _fail("provider_error", specialist=specialist)
        summary = result.response.content or ""
        ledger = None
        if loop_cfg.compaction_ledger_enabled:
            summary, ledger = parse_compaction_output(
                summary, prior_ledger=prior_ledger
            )
        attempt_events = result.events

    if not valid_compaction(
        summary,
        projection,
        bootstrap_count=len(loop_cfg.bootstrap_messages),
        ledger=ledger,
    ):
        return _fail("not_shrinking", specialist=specialist)

    if cancel_ev.is_set():
        return _fail("cancelled", specialist=specialist)
    busy = await _busy_code(scheduler, thread_key, sid)
    if busy is not None:
        return _fail(busy, specialist=specialist)

    try:
        raw_epoch_events = compaction_events(
            summary, surface, turn=turn, step=1, ledger=ledger
        )
    except InvariantViolation:
        return _fail("unresolved_tools", specialist=specialist)

    pre_tokens = (
        v2_outcome.pre_tokens
        if v2_outcome is not None
        else request_token_estimate(projection.request)
    )
    raw_retained = raw_epoch_events[0].payload.get("retained_from_seq")
    retained_from = (
        raw_retained
        if isinstance(raw_retained, int) and not isinstance(raw_retained, bool)
        else None
    )
    base_payload = dict(raw_epoch_events[0].payload)
    post_surface = tuple(
        Event(
            session_id=sid,
            seq=preflight_seq + len(attempt_events) + 2 + idx,
            turn=ev.turn,
            step=ev.step,
            attempt=ev.attempt,
            writer_epoch=0,
            event_id=ev.event_id,
            event_type=ev.event_type,
            surface_op=ev.surface_op,
            payload=(base_payload if idx == 0 else dict(ev.payload)),
            occurred_at="",
        )
        for idx, ev in enumerate(raw_epoch_events)
    ) + tuple(
        e
        for e in surface
        if retained_from is not None
        and e.seq >= retained_from
        and e.surface_op != SurfaceOp.EPOCH
    )
    post_tokens = surface_token_estimate(
        post_surface, loop_cfg, session_id=sid, turn=turn, step=1
    )
    compression_ratio = (
        round(max(0.0, (pre_tokens - post_tokens) / pre_tokens), 4)
        if pre_tokens > 0
        else 0.0
    )
    if v2_outcome is not None:
        usage = v2_outcome.usage
        duration_ms = v2_outcome.duration_ms
        finish_reason = v2_outcome.finish_reason
        retry_count = v2_outcome.retry_count
    else:
        usage = usage_dict(result.response.usage)
        duration_ms = wall_duration_ms
        finish_reason = str(result.response.finish_reason.value)
        retry_count = 0
    telemetry: dict[str, Any] = {
        "trigger": "manual",
        "profile": profile,
        "pre_tokens": pre_tokens,
        "post_tokens": post_tokens,
        "compression_ratio": compression_ratio,
        "usage": usage,
        "duration_ms": duration_ms,
        "finish_reason": finish_reason,
        "retry_count": retry_count,
        "ledger_item_count": count_ledger_items(ledger or ""),
        "open_handles": {
            "task_ids": list(v2_outcome.index.handles.task_ids),
            "job_ids": list(v2_outcome.index.handles.job_ids),
        }
        if v2_outcome is not None
        else None,
        "prev_compaction_seq": prev_compaction_seq,
    }
    epoch_events = (
        replace(
            raw_epoch_events[0],
            payload={**base_payload, **telemetry},
        ),
        *raw_epoch_events[1:],
    )

    batch = [
        NewEvent(
            EventType.TURN_START,
            turn,
            0,
            payload={"trigger": "manual_compact"},
        ),
        NewEvent(EventType.STEP_START, turn, 1),
        *attempt_events,
        *epoch_events,
        NewEvent(
            EventType.STEP_END, turn, 1, payload={"status": "compacted"}
        ),
        NewEvent(
            EventType.TURN_END, turn, 1, payload={"status": "succeeded"}
        ),
    ]

    def _check_unchanged(current: Sequence[Event]) -> None:
        cur_seq = current[-1].seq if current else 0
        if cur_seq != preflight_seq:
            raise InvariantViolation("Session advanced during compaction")
        if (
            pending_approval(current) is not None
            or pending_inputs(current)
            or repair_events(current).interrupted_turns
        ):
            raise InvariantViolation("Session state changed during compaction")

    try:
        await attach_writer_with_check(
            store, sid, _check_unchanged, initial_events=batch
        )
    except InvariantViolation:
        return _fail("concurrent_update", specialist=specialist)

    retained = [
        Message(role="system", content=loop_cfg.system_prompt),
        *loop_cfg.bootstrap_messages,
        compaction_message({"summary": summary.strip(), "ledger": ledger}),
    ]
    if projection.working_context is not None:
        retained.append(projection.working_context)
    after_req = CandidateRequest(
        session_id=sid,
        turn=turn,
        step=1,
        messages=tuple(retained),
        tools=tool_specs or (),
    )
    before_tokens = max(
        1, (len(projection.request.canonical_bytes()) + 3) // 4
    )
    after_tokens = max(1, (len(after_req.canonical_bytes()) + 3) // 4)
    overhead = _compact_overhead_bytes(
        frozen_sys, loop_cfg.bootstrap_messages, tool_specs
    )
    CONTEXT_METERS.evict(sid)
    snapshot = await CONTEXT_METERS.snapshot_for(
        store,
        sid,
        specialist=specialist,
        context_window=loop_cfg.context_window,
        output_reserve=loop_cfg.output_reserve,
        base_overhead_bytes=overhead,
        can_compact=True,
    )
    return {
        "ok": True,
        "action": "compact",
        "specialist": specialist,
        "before_tokens": before_tokens,
        "after_tokens": after_tokens,
        "compactions": snapshot["totals"]["compactions"],
        "context": snapshot,
        **telemetry,
    }


async def compact_for_action(
    scheduler: NikaScheduler, action: ControlAction
) -> dict[str, Any]:
    """Validate target resident session and run non-blocking compaction."""
    tk = action.thread_key
    ledger = scheduler._deps.ledger
    role = (
        action.target.strip()
        or action.text.strip()
        or await ledger.get_focus_specialist(tk)
        or "main"
    )
    from .scheduler import _lookup_pack

    if _lookup_pack(scheduler._deps.packs, role) is None:
        return _fail("unknown_specialist", specialist=role)
    thread = await ledger.get_thread(tk)
    if thread is None:
        return _fail("thread_not_found", specialist=role)
    if thread.archived_at:
        return _fail("archived", specialist=role)
    agent_task = await ledger.get_latest_card_agent(tk, role)
    if agent_task is None or not agent_task.session_id:
        return _fail("empty_session", specialist=role)
    sid = agent_task.session_id
    lock = maintenance_lock_for(sid)
    if lock.locked():
        return _fail("maintenance_in_progress", specialist=role)
    cancel_ev = asyncio.Event()
    _COMPACT_CANCELS[sid] = cancel_ev
    await lock.acquire()
    try:
        return await _execute_compact(
            scheduler, thread_key=tk, specialist=role, sid=sid
        )
    finally:
        lock.release()
        if _COMPACT_CANCELS.get(sid) is cancel_ev:
            _COMPACT_CANCELS.pop(sid, None)
