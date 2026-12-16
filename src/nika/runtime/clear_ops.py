"""Idle-guarded `/clear` committed as an in-place nextloop EPOCH.

Spec / Ownership:
- Checks busy/approval/executing-runner state on the TARGET resident session
  only (never `thread.active_task_id`), so `main` can clear an idle peer while
  `main` itself is running; turns wait on the resident per-session maintenance
  lock before attaching a writer.
- Normal path performs exactly ONE `load_recovery` and ONE conditional atomic
  write: any orphan approval cancel, interrupted-turn repair events, log-only
  orphan-input markers, and the `(TURN_START, COMPACTION(EPOCH), TURN_END)`
  clear boundary are committed in a single `attach_writer_with_check` batch.
- Calls `compaction_events(summary, (), ...)` with an empty surface tuple so
  pre-clear WorkingContext is never re-appended, and purges the resident
  `SessionActor.inbox` so cancelled-turn steers never leak into the next turn.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from nextloop import (
    Event,
    EventType,
    InvariantViolation,
    Message,
    NewEvent,
    PendingInput,
    SurfaceOp,
)
from nextloop.adapters.capabilities import attach_writer_with_check
from nextloop.events.approval import approval_decision_event, pending_approval
from nextloop.events.codec import message_to_data
from nextloop.events.pending import pending_inputs
from nextloop.events.project import compaction_events
from nextloop.events.repair import pending_final_messages, repair_events

from nika.core.context_meter import CONTEXT_METERS, DEFAULT_OVERHEAD_BYTES
from nika.skills.packs import is_hidden_specialist
from nika.workspace.plan_mode import invalidate_plan_cache

from .compact_ops import compact_lock_for, surface_message_bytes

if TYPE_CHECKING:
    from .scheduler import NikaScheduler

CLEAR_SUMMARY = "(Context cleared by /clear. Ignore all prior conversation.)"

CLEAR_ERROR_TEXT: dict[str, str] = {
    "thread_not_found": "当前会话不存在",
    "archived": "会话已归档，请先取消归档再清空上下文",
    "unknown_specialist": "未知分身，无法清空上下文",
    "empty_session": "当前分身还没有可清空的上下文",
    "session_busy": "该分身正在运行或有排队任务，请先停止/取消旧任务或等完成后再清空",
    "clear_in_progress": "正在清空上下文，请稍候",
    "compact_in_progress": "正在整理上下文，请稍候",
    "approval_pending": "有待拍板的工具调用或计划，请先批准或拒绝",
    "pending_inputs": "有尚未处理的消息，请等本轮开始后再清空",
    "interrupted_turn": "上次执行意外中断且未能自动闭合，请先续跑恢复后再清空",
    "concurrent_update": "会话已有新进展，已取消本次清空",
}

# Resident per-session locks: never pop on release, so a queued waiter waking
# from `lock` can never race a subsequent /clear on a freshly created lock.
_CLEAR_LOCKS: dict[str, asyncio.Lock] = {}
_SUBSTANTIVE_TYPES = frozenset(
    {
        EventType.USER_MESSAGE,
        EventType.ASSISTANT_MESSAGE,
        EventType.TOOL_RESULT,
        EventType.RECONCILIATION_RESULT,
    }
)


def clear_lock_for(session_id: str) -> asyncio.Lock | None:
    """Return the resident per-session maintenance lock, if one exists."""
    return _CLEAR_LOCKS.get(session_id)


def _fail(code: str, *, specialist: str = "") -> dict[str, Any]:
    return {
        "ok": False,
        "action": "clear",
        "code": code,
        "specialist": specialist,
        "error": CLEAR_ERROR_TEXT[code],
    }


def _has_substantive_surface(surface: Sequence[Event]) -> bool:
    for event in surface:
        if event.event_type in _SUBSTANTIVE_TYPES:
            return True
        if (
            event.event_type == EventType.COMPACTION
            and str(event.payload.get("summary") or "").strip() != CLEAR_SUMMARY
        ):
            return True
    return False


async def _target_session_state_code(
    scheduler: NikaScheduler, sid: str
) -> str | None:
    """Inspect ONLY the target session's tasks (never `thread.active_task_id`)."""
    if sid in scheduler._bridges or scheduler._runs.is_session_executing(sid):
        return "session_busy"
    ledger = scheduler._deps.ledger
    if await ledger.get_active_session_task(sid) is not None:
        return "session_busy"
    if await ledger.get_waiting_session_task(sid) is not None:
        return "approval_pending"
    return None


def _orphan_input_markers(
    inputs: Sequence[PendingInput], *, turn: int
) -> list[NewEvent]:
    """Log-only consumption markers so cancelled-turn inputs never replay post-clear."""
    return [
        NewEvent(
            EventType.USER_MESSAGE,
            turn,
            0,
            surface_op=SurfaceOp.NONE,
            payload={
                "input_id": item.input_id,
                "message": message_to_data(Message("user", item.content)),
                "cleared": True,
            },
        )
        for item in inputs
    ]


def _cached_before_tokens(sid: str, specialist: str, surface: Sequence[Event]) -> int:
    cached = CONTEXT_METERS.snapshot_cached(
        sid, specialist=specialist, can_compact=False
    )
    used = int(cached.get("used_tokens") or 0)
    if used > 0:
        return used
    if surface:
        return (DEFAULT_OVERHEAD_BYTES + surface_message_bytes(surface) + 3) // 4
    return 0


async def _execute_clear(
    scheduler: NikaScheduler, *, thread_key: str, specialist: str, sid: str
) -> dict[str, Any]:
    deps = scheduler._deps
    store = deps.store
    busy = await _target_session_state_code(scheduler, sid)
    if busy is not None:
        return _fail(busy, specialist=specialist)

    history = tuple(await store.load_recovery(sid))
    if repair_events(history).interrupted_turns and pending_final_messages(history):
        # Preserve undelivered-final recovery semantics via AgentLoop.recover;
        # all other orphan states are folded into our single atomic batch below.
        await scheduler._repair_unclosed_turns_before_run(sid)
        history = tuple(await store.load_recovery(sid))
        busy = await _target_session_state_code(scheduler, sid)
        if busy is not None:
            return _fail(busy, specialist=specialist)

    repair = repair_events(history)
    request = pending_approval(history)
    orphan_inputs = pending_inputs(history)
    surface = tuple(await store.load_surface(sid))
    before_tokens = _cached_before_tokens(sid, specialist, surface)

    committed_tail_from_turn = 0
    committed_tail_to_turn = 0
    if _has_substantive_surface(surface) or repair.events or request or orphan_inputs:
        preflight_seq = history[-1].seq if history else 0
        next_turn = (history[-1].turn if history else 0) + 1
        committed_tail_from_turn = (
            min(repair.interrupted_turns) if repair.interrupted_turns else next_turn
        )
        committed_tail_to_turn = next_turn
        prefix_events: list[NewEvent] = []
        if request is not None:
            prefix_events.append(
                approval_decision_event(
                    EventType.APPROVAL_CANCELLED,
                    request,
                    {},
                    turn=request.origin_turn,
                    step=request.origin_step,
                    cause="clear",
                )
            )
        if repair.events:
            prefix_events.extend(repair.events)
        if orphan_inputs:
            prefix_events.extend(_orphan_input_markers(orphan_inputs, turn=next_turn))

        # Empty surface tuple prevents nextloop from re-appending WorkingContext.
        # Tag trigger="clear" so ContextMeter does not count this as a compaction.
        epoch_events = tuple(
            replace(ev, payload={**ev.payload, "trigger": "clear"})
            for ev in compaction_events(CLEAR_SUMMARY, (), turn=next_turn, step=1)
        )
        batch = [
            *prefix_events,
            NewEvent(
                EventType.TURN_START, next_turn, 0, payload={"trigger": "clear"}
            ),
            *epoch_events,
            NewEvent(
                EventType.TURN_END, next_turn, 1, payload={"status": "succeeded"}
            ),
        ]

        # Recheck right before CAS (while holding the session clear lock) so a
        # newly queued/running turn is never hijacked after preflight.
        busy = await _target_session_state_code(scheduler, sid)
        if busy is not None:
            return _fail(busy, specialist=specialist)

        def _check_unchanged(current: Sequence[Event]) -> None:
            # Append-only log: identical tail seq implies byte-identical prefix.
            if (current[-1].seq if current else 0) != preflight_seq:
                raise InvariantViolation("Session advanced during clear")

        try:
            await attach_writer_with_check(
                store, sid, _check_unchanged, initial_events=batch
            )
        except InvariantViolation:
            return _fail("concurrent_update", specialist=specialist)

    # Purge resident in-memory steer inbox while the session is idle + locked.
    actor = scheduler._loop._actors.get(sid)
    if actor is not None:
        actor.inbox.clear()
    scheduler.release_session_caches([sid])
    invalidate_plan_cache(sid)

    from .scheduler import _lookup_pack, _with_provider_context_window

    pack = _lookup_pack(deps.packs, specialist) or _lookup_pack(deps.packs, "main")
    if pack is None:
        return _fail("unknown_specialist", specialist=specialist)
    provider = (
        deps.provider_resolver(specialist)
        if deps.provider_resolver is not None
        else deps.provider
    )
    loop_cfg = _with_provider_context_window(pack.loop_config, provider)
    tail: Sequence[Event] = ()
    load_range = getattr(store, "load_turn_range", None)
    if committed_tail_to_turn and callable(load_range):
        preflight_seq = history[-1].seq if history else 0
        tail = tuple(
            ev
            for ev in await load_range(
                sid, committed_tail_from_turn, committed_tail_to_turn
            )
            if ev.seq > preflight_seq
        )
    CONTEXT_METERS.fold_events(sid, [*history, *tail])
    meter = CONTEXT_METERS.meter_for(sid)
    meter.set_config(
        context_window=loop_cfg.context_window,
        output_reserve=loop_cfg.output_reserve,
    )
    snapshot = meter.snapshot(
        session_id=sid, specialist=specialist, can_compact=True
    )
    after_tokens = int(snapshot.get("used_tokens") or 0)
    if before_tokens <= after_tokens:
        before_tokens = after_tokens
    return {
        "ok": True,
        "action": "clear",
        "specialist": specialist,
        "before_tokens": before_tokens,
        "after_tokens": after_tokens,
        "context": snapshot,
    }


@asynccontextmanager
async def clear_resident_session(
    scheduler: NikaScheduler,
    *,
    thread_key: str,
    specialist: str = "",
    allow_empty: bool = False,
) -> AsyncIterator[dict[str, Any]]:
    """Clear the target resident session while holding its maintenance lock.

    Callers such as `message_peer(clear_context=True)` keep the lock across the
    subsequent task enqueue so no competing message can slip in between.
    """
    ledger = scheduler._deps.ledger
    role = (
        specialist.strip()
        or await ledger.get_focus_specialist(thread_key)
        or "main"
    )
    from .scheduler import _lookup_pack

    if _lookup_pack(
        scheduler._deps.packs, role
    ) is None or is_hidden_specialist(scheduler._deps.packs, role):
        yield _fail("unknown_specialist", specialist=role)
        return
    thread = await ledger.get_thread(thread_key)
    if thread is None:
        yield _fail("thread_not_found", specialist=role)
        return
    if thread.archived_at:
        yield _fail("archived", specialist=role)
        return
    agent_task = await ledger.get_latest_card_agent(thread_key, role)
    if agent_task is None or not agent_task.session_id:
        if allow_empty:
            yield {
                "ok": True,
                "action": "clear",
                "specialist": role,
                "already_empty": True,
                "before_tokens": 0,
                "after_tokens": 0,
            }
            return
        yield _fail("empty_session", specialist=role)
        return
    sid = agent_task.session_id
    lock = _CLEAR_LOCKS.setdefault(sid, asyncio.Lock())
    if lock.locked():
        yield _fail("clear_in_progress", specialist=role)
        return
    compact_lock = compact_lock_for(sid)
    if compact_lock is not None and compact_lock.locked():
        yield _fail("compact_in_progress", specialist=role)
        return
    await lock.acquire()
    try:
        yield await _execute_clear(
            scheduler, thread_key=thread_key, specialist=role, sid=sid
        )
    finally:
        lock.release()


async def clear_for_session(
    scheduler: NikaScheduler,
    *,
    thread_key: str,
    specialist: str = "",
    allow_empty: bool = False,
) -> dict[str, Any]:
    """Validate the target resident session and commit an in-place clear EPOCH."""
    async with clear_resident_session(
        scheduler,
        thread_key=thread_key,
        specialist=specialist,
        allow_empty=allow_empty,
    ) as res:
        return res
