"""Idle-guarded `/clear` committed as an in-place nextloop EPOCH.

Spec / Ownership:
- Checks busy/approval/pending state on the TARGET resident session only, so
  `main` can clear an idle peer while `main` itself is running.
- Repairs orphaned unclosed turns BEFORE the EPOCH so recovered tool outcomes
  never land after the clear boundary.
- Calls `compaction_events(summary, (), ...)` with an empty surface tuple so
  pre-clear session WorkingContext is not re-appended after the EPOCH.
- Commits (TURN_START, COMPACTION(EPOCH), TURN_END) in one
  `attach_writer_with_check` transaction guarded by seq + recovery invariants.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from nextloop import (
    CandidateRequest,
    Event,
    EventType,
    InvariantViolation,
    Message,
    NewEvent,
)
from nextloop.adapters.capabilities import attach_writer_with_check
from nextloop.events.approval import pending_approval
from nextloop.events.pending import pending_inputs
from nextloop.events.project import (
    compaction_events,
    compaction_message,
    project_events,
)
from nextloop.events.repair import repair_events

from nika.contracts import TaskStatus
from nika.core.context_meter import CONTEXT_METERS
from nika.skills.packs import is_hidden_specialist
from nika.workspace.plan_mode import invalidate_plan_cache

from .compact_ops import (
    _compact_overhead_bytes,
    _resident_tool_specs,
    compact_lock_for,
)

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
    """Return the active per-session clear lock, if one exists."""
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
    scheduler: NikaScheduler, thread_key: str, sid: str
) -> str | None:
    """Inspect ONLY the target session's tasks (never `thread.active_task_id`)."""
    if sid in scheduler._bridges:
        return "session_busy"
    ledger = scheduler._deps.ledger
    if await ledger.get_active_session_task(sid) is not None:
        return "session_busy"
    for task in await ledger.list_open_card_tasks(thread_key):
        if task.session_id == sid:
            if task.status == TaskStatus.NEED_DECISION:
                return "approval_pending"
            return "session_busy"
    return None


def _history_guard_code(history: Sequence[Event]) -> str | None:
    if pending_approval(history) is not None:
        return "approval_pending"
    if pending_inputs(history):
        return "pending_inputs"
    if repair_events(history).interrupted_turns:
        return "interrupted_turn"
    return None


async def _execute_clear(
    scheduler: NikaScheduler, *, thread_key: str, specialist: str, sid: str
) -> dict[str, Any]:
    deps = scheduler._deps
    store = deps.store
    busy = await _target_session_state_code(scheduler, thread_key, sid)
    if busy is not None:
        return _fail(busy, specialist=specialist)

    history = tuple(await store.load_recovery(sid))
    code = _history_guard_code(history)
    if code == "interrupted_turn":
        # Close orphaned crash/interrupted turns BEFORE writing the EPOCH.
        await scheduler._repair_unclosed_turns_before_run(sid)
        history = tuple(await store.load_recovery(sid))
        busy = await _target_session_state_code(scheduler, thread_key, sid)
        if busy is not None:
            return _fail(busy, specialist=specialist)
        code = _history_guard_code(history)
    if code is not None:
        return _fail(code, specialist=specialist)

    from .scheduler import _lookup_pack, _with_provider_context_window

    pack = _lookup_pack(deps.packs, specialist) or _lookup_pack(deps.packs, "main")
    if pack is None:
        return _fail("unknown_specialist", specialist=specialist)
    frozen_sys = scheduler._prefixes.assemble(
        session_id=sid,
        base_system_prompt=pack.loop_config.system_prompt,
        specialist=specialist,
    )
    provider = (
        deps.provider_resolver(specialist)
        if deps.provider_resolver is not None
        else deps.provider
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
    overhead = _compact_overhead_bytes(
        frozen_sys, loop_cfg.bootstrap_messages, tool_specs
    )
    surface = tuple(await store.load_surface(sid))
    preflight_seq = history[-1].seq if history else 0
    turn = (history[-1].turn if history else 0) + 1
    retained = (
        Message(role="system", content=loop_cfg.system_prompt),
        *loop_cfg.bootstrap_messages,
        compaction_message({"summary": CLEAR_SUMMARY}),
    )
    after_req = CandidateRequest(
        session_id=sid,
        turn=turn,
        step=1,
        messages=retained,
        tools=tool_specs or (),
    )
    after_tokens = max(1, (len(after_req.canonical_bytes()) + 3) // 4)

    if _has_substantive_surface(surface):
        projection = project_events(
            surface,
            session_id=sid,
            turn=turn,
            step=1,
            config=loop_cfg,
            tools=tool_specs or (),
        )
        before_tokens = max(1, (len(projection.request.canonical_bytes()) + 3) // 4)
        # Empty surface tuple prevents nextloop from re-appending WorkingContext.
        epoch_events = compaction_events(CLEAR_SUMMARY, (), turn=turn, step=1)
        batch = [
            NewEvent(
                EventType.TURN_START, turn, 0, payload={"trigger": "clear"}
            ),
            *epoch_events,
            NewEvent(
                EventType.TURN_END, turn, 1, payload={"status": "succeeded"}
            ),
        ]

        def _check_unchanged(current: Sequence[Event]) -> None:
            cur_seq = current[-1].seq if current else 0
            if cur_seq != preflight_seq:
                raise InvariantViolation("Session advanced during clear")
            if _history_guard_code(current) is not None:
                raise InvariantViolation("Session state changed during clear")

        try:
            await attach_writer_with_check(
                store, sid, _check_unchanged, initial_events=batch
            )
        except InvariantViolation:
            return _fail("concurrent_update", specialist=specialist)
    else:
        before_tokens = after_tokens

    scheduler.release_session_caches([sid])
    invalidate_plan_cache(sid)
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
        "action": "clear",
        "specialist": specialist,
        "before_tokens": before_tokens,
        "after_tokens": after_tokens,
        "context": snapshot,
    }


async def clear_for_session(
    scheduler: NikaScheduler, *, thread_key: str, specialist: str = ""
) -> dict[str, Any]:
    """Validate the target resident session and commit an in-place clear EPOCH."""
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
        return _fail("unknown_specialist", specialist=role)
    thread = await ledger.get_thread(thread_key)
    if thread is None:
        return _fail("thread_not_found", specialist=role)
    if thread.archived_at:
        return _fail("archived", specialist=role)
    agent_task = await ledger.get_latest_card_agent(thread_key, role)
    if agent_task is None or not agent_task.session_id:
        return _fail("empty_session", specialist=role)
    sid = agent_task.session_id
    existing = _CLEAR_LOCKS.get(sid)
    if existing is not None and existing.locked():
        return _fail("clear_in_progress", specialist=role)
    compact_lock = compact_lock_for(sid)
    if compact_lock is not None and compact_lock.locked():
        return _fail("compact_in_progress", specialist=role)
    lock = asyncio.Lock()
    _CLEAR_LOCKS[sid] = lock
    await lock.acquire()
    try:
        return await _execute_clear(
            scheduler, thread_key=thread_key, specialist=role, sid=sid
        )
    finally:
        lock.release()
        if _CLEAR_LOCKS.get(sid) is lock:
            _CLEAR_LOCKS.pop(sid, None)
