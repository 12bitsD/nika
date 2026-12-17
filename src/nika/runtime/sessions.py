"""Surface-event message projection and cross-entry 'session_ctl' tool.

Spec / Ownership:
- Single source of truth for projecting nextloop surface events into
  (turn, occurred_at, role, content) records (shared by session_ctl, export,
  and dreaming).
- Owns 'session_ctl' actions ('recent', 'inspect', 'working_context');
  action enum and integer bounds are enforced upstream by ToolSpec schema.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from nextloop import (
    Completed,
    Event,
    EventStore,
    EventType,
    SurfaceOp,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)
from nextloop.events.codec import message_from_data
from nextloop.events.project import (
    make_clear_working_context_message,
    make_working_context_message,
)

from nika.contracts import TaskKind, TaskStatus
from nika.core.attachments import AttachmentStore
from nika.core.history_boundary import ForkError
from nika.core.tool_actions import ActionSchema, ActionSpec
from nika.core.tools import NikaToolRuntime
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import (
    ThreadTitleMatch,
    display_thread_title,
    normalize_custom_title,
)

from .fork_ops import fork_thread


def iter_surface_messages(
    events: Sequence[Event],
    *,
    exclude_working_context: bool = True,
) -> list[tuple[int, str, str, str]]:
    """Decode surface message events into (turn, occurred_at, role, content)."""
    out: list[tuple[int, str, str, str]] = []
    for ev in events:
        raw_msg = ev.payload.get("message")
        if not isinstance(raw_msg, Mapping):
            continue
        try:
            msg = message_from_data(raw_msg)
        except (KeyError, TypeError, ValueError):
            continue
        content = msg.content or ""
        if msg.role == "user" and content.startswith(
            "Available Skills:\n- "
        ):
            head, sep, rest = content.partition("\n\n")
            if sep and all(
                line.startswith("- ") for line in head.splitlines()[1:]
            ):
                content = rest
        if exclude_working_context and (
            ev.surface_op == SurfaceOp.NONE
            or ev.event_type
            not in (EventType.USER_MESSAGE, EventType.ASSISTANT_MESSAGE)
            or not content.strip()
            or content.startswith("[WorkingContext")
        ):
            continue
        out.append((ev.turn, ev.occurred_at, msg.role, content))
    return out


def _turn_outcome_note(ev: Event) -> str:
    status = str(ev.payload.get("status", "")).strip()
    if not status or status == "completed":
        return ""
    error = " ".join(str(ev.payload.get("error", "")).split())[:200]
    if error:
        return f"[{status}: {error}]"
    return f"[{status}: turn ended before assistant reply]"


def _turn_outcome_notes(events: Sequence[Event]) -> dict[int, str]:
    notes: dict[int, str] = {}
    tool_turns: set[int] = set()
    closed_turns: set[int] = set()
    for ev in events:
        if ev.event_type == EventType.TOOL_CALL:
            tool_turns.add(ev.turn)
        elif ev.event_type == EventType.TURN_END:
            closed_turns.add(ev.turn)
            note = _turn_outcome_note(ev)
            if note:
                notes[ev.turn] = note
    for turn in tool_turns - closed_turns:
        notes.setdefault(
            turn, "[interrupted: tool call has no recorded turn end]"
        )
    return notes


def _extract_turns(
    events: Sequence[Event], *, notes: Mapping[int, str] | None = None
) -> list[tuple[str, str, str]]:
    """Group surface messages into (timestamp, user, assistant) tuples."""
    user_texts: dict[int, str] = {}
    assistant_texts: dict[int, str] = {}
    timestamps: dict[int, str] = {}
    turn_notes = _turn_outcome_notes(events) if notes is None else notes
    for turn, ts, role, content in iter_surface_messages(events):
        timestamps[turn] = ts
        text = content.strip()
        if role == "user":
            user_texts.setdefault(turn, text)
        elif role == "assistant":
            assistant_texts[turn] = text
    turns = sorted(set(user_texts) | set(assistant_texts))
    return [
        (
            timestamps.get(t, ""),
            user_texts.get(t, ""),
            assistant_texts.get(t, "") or turn_notes.get(t, ""),
        )
        for t in turns
    ]


async def _with_tail_turn_notes(
    store: EventStore,
    sid: str,
    surface: Sequence[Event],
    turns: list[tuple[str, str, str]],
    *,
    tail: int,
) -> list[tuple[str, str, str]]:
    """Annotate silent tail turns without loading full recovery history."""
    window = turns[-tail:] if tail > 0 else turns
    if not window or all(a for _, _, a in window):
        return turns
    turn_ids = sorted({t for t, _, _, _ in iter_surface_messages(surface)})
    if tail > 0:
        turn_ids = turn_ids[-tail:]
    missing = [
        tid
        for tid, (_, _, a) in zip(turn_ids, window, strict=False)
        if not a
    ]
    if not missing:
        return turns
    load_range = getattr(store, "load_turn_range", None)
    events = (
        await load_range(sid, missing[0], missing[-1])
        if callable(load_range)
        else await store.load_recovery(sid)
    )
    return _extract_turns(surface, notes=_turn_outcome_notes(events))


async def _thread_title_for(ledger: NikaLedger, thread_key: str) -> str:
    thread = await ledger.get_thread(thread_key)
    if thread is None:
        return thread_key
    auto = (await ledger.first_prompts_for_threads([thread_key])).get(
        thread_key, ""
    )
    return display_thread_title(thread, auto) or thread_key


async def _summarize_session(
    store: EventStore, ledger: NikaLedger, sid: str
) -> tuple[str, str] | None:
    surface = await store.load_surface(sid)
    turns = _extract_turns(surface, notes={})
    if not turns:
        return None
    turns = await _with_tail_turn_notes(store, sid, surface, turns, tail=1)
    updated_at = turns[-1][0]
    task = await ledger.get_task_by_session(sid)
    identity = task.thread_key if task is not None else sid
    title = (
        await _thread_title_for(ledger, identity)
        if task is not None
        else sid
    )
    line = (
        f'- title="{title}" | session_id={sid} | entry={identity} '
        f"| updated={updated_at}\n"
        f"  first_user: {turns[0][1][:120]}\n  last_reply: {turns[-1][2][:120]}"
    )
    return updated_at, line


def _format_title_matches(matches: Sequence[ThreadTitleMatch]) -> str:
    if not matches:
        return "没有找到匹配的会话。"
    lines = [
        f'- title="{m.title}" | thread_key={m.thread.thread_key} '
        f"| session_id={m.session_id} | updated={m.thread.updated_at}"
        for m in matches
    ]
    return "\n".join(lines)


async def _resolve_thread_match_by_title(
    ledger: NikaLedger, title: str
) -> ThreadTitleMatch:
    matches = await ledger.search_threads_by_title(title, limit=5)
    if not matches:
        raise ValueError(f"未找到名为「{title}」的会话")
    exact = [m for m in matches if m.title == title]
    chosen = exact[0] if exact else (matches[0] if len(matches) == 1 else None)
    if chosen is None:
        raise ValueError(
            f"「{title}」匹配到多个会话，请精确指定：\n"
            + _format_title_matches(matches)
        )
    return chosen


async def _resolve_session_id_by_title(
    ledger: NikaLedger, title: str
) -> str:
    chosen = await _resolve_thread_match_by_title(ledger, title)
    if not chosen.session_id:
        raise ValueError(f"会话「{chosen.title}」还没有可读取的对话记录")
    return chosen.session_id


async def _rename_session(
    ledger: NikaLedger,
    current_session_id: str,
    new_title: str,
    *,
    target_title: str = "",
) -> Completed:
    cleaned = normalize_custom_title(new_title)
    if not cleaned:
        raise ValueError("新会话标题不能为空")
    if target_title.strip():
        matches = await ledger.search_threads_by_title(
            target_title.strip(), limit=5
        )
        if not matches:
            raise ValueError(f"未找到名为「{target_title}」的会话")
        tk = matches[0].thread.thread_key
    else:
        task = await ledger.get_task_by_session(current_session_id)
        if task is None:
            raise ValueError("无法确定当前会话，请提供 target_title")
        tk = task.thread_key
    if await ledger.get_thread(tk) is None:
        raise ValueError(f"会话 {tk} 不存在")
    await ledger.set_thread_title(tk, cleaned)
    return Completed(f'已将会话 {tk} 命名为「{cleaned}」（{len(cleaned)}/20 字）。')


async def _candidate_session_ids(
    store: EventStore,
    ledger: NikaLedger,
    current_session_id: str,
    limit: int,
) -> list[str]:
    threads = await ledger.list_threads(limit=limit * 2)
    sids: list[str] = []
    for th in threads:
        sid = th.last_session_id or ""
        if sid and sid != current_session_id and sid not in sids:
            sids.append(sid)
        if len(sids) >= limit:
            return sids
    if sids:
        return sids
    return [
        sid for sid in await store.session_ids() if sid != current_session_id
    ]


async def _recent_sessions(
    store: EventStore,
    ledger: NikaLedger,
    current_session_id: str,
    limit: int,
) -> Completed:
    """List up to `limit` most recently updated non-current sessions."""
    sids = await _candidate_session_ids(
        store, ledger, current_session_id, limit
    )
    raw_items = [await _summarize_session(store, ledger, sid) for sid in sids]
    summaries = [item for item in raw_items if item is not None]
    summaries.sort(key=lambda item: item[0], reverse=True)
    chosen = [line for _, line in summaries[:limit]]
    if not chosen:
        return Completed("No other recent sessions found.")
    return Completed("\n".join(chosen))


async def _inspect_session(
    store: EventStore,
    ledger: NikaLedger,
    session_id: str,
    last_turns: int,
    *,
    title: str = "",
) -> Completed:
    """Return the last `last_turns` user/assistant exchanges of a session."""
    cleaned = session_id.strip()
    if not cleaned and title.strip():
        cleaned = await _resolve_session_id_by_title(ledger, title.strip())
    if not cleaned:
        raise ValueError("session_id or title is required for inspect")
    surface = await store.load_surface(cleaned)
    turns = _extract_turns(surface, notes={})
    if not turns:
        return Completed(f"Session '{cleaned}' has no recorded turns.")
    turns = await _with_tail_turn_notes(
        store, cleaned, surface, turns, tail=last_turns
    )
    blocks = [
        f"[Turn @ {ts}]\nUser: {u}\nAssistant: {a}"
        for ts, u, a in turns[-last_turns:]
    ]
    return Completed("\n\n".join(blocks))


def _update_working_context(content: str) -> Completed:
    """Set or clear session-scoped WorkingContext via additional_messages."""
    if not content.strip():
        msg = make_clear_working_context_message(scope="session")
        return Completed("WorkingContext cleared.", additional_messages=(msg,))
    msg = make_working_context_message(content, scope="session")
    return Completed("WorkingContext updated.", additional_messages=(msg,))


def _latest_settled_task_id(tasks: Sequence[Any]) -> str:
    terminal = {
        TaskStatus.DONE.value,
        TaskStatus.FAILED.value,
        TaskStatus.INTERRUPTED.value,
    }
    settled = [
        str(t.task_id)
        for t in tasks
        if t.kind == TaskKind.INGRESS
        and t.parent_task_id is None
        and t.status.value in terminal
    ]
    return settled[-1] if settled else ""


async def _fork_session(
    ledger: NikaLedger,
    store: EventStore,
    attachments: AttachmentStore | None,
    current_session_id: str,
    operation_id: str | None,
    *,
    title: str = "",
    target_title: str = "",
) -> Completed:
    cleaned = normalize_custom_title(title) if title.strip() else ""
    if target_title.strip():
        match = await _resolve_thread_match_by_title(
            ledger, target_title.strip()
        )
        tk = match.thread.thread_key
        anchor = ""
    else:
        task = await ledger.get_task_by_session(current_session_id)
        if task is None:
            raise ValueError("无法确定当前会话，请提供 target_title")
        tk = task.thread_key
        anchor = _latest_settled_task_id(
            await ledger.list_tasks_for_thread(tk)
        )
        if not anchor:
            raise ValueError("当前会话还没有已结束的轮次，暂时无法分叉")
    call_id = operation_id or uuid.uuid4().hex
    try:
        result = await fork_thread(
            ledger,
            store,
            attachments,
            thread_key=tk,
            anchor_task_id=anchor,
            title=cleaned,
            idempotency_key=f"session_ctl_fork:{current_session_id}:{call_id}",
        )
    except ForkError as exc:
        raise ValueError(f"分叉失败（{exc}）") from exc
    child_sid = result.session_map.get(current_session_id, "")
    suffix = f" | session_id={child_sid}" if child_sid else ""
    return Completed(
        f"已分叉会话「{result.title}」 | thread_key={result.thread_key}{suffix}"
    )


SESSION_CTL_ACTION_SCHEMA = ActionSchema(
    field="action",
    actions={
        "recent": ActionSpec(
            properties={
                "limit": {
                    "type": "integer",
                    "description": "返回条数（1-20，默认 5）",
                }
            }
        ),
        "find": ActionSpec(
            required=("query",),
            properties={
                "query": {
                    "type": "string",
                    "description": "按会话标题关键字查找，返回标题、thread_key 与 session_id",
                },
                "limit": {
                    "type": "integer",
                    "description": "返回条数（1-20，默认 10）",
                },
            },
        ),
        "inspect": ActionSpec(
            properties={
                "session_id": {"type": "string", "description": "目标会话 ID"},
                "title": {
                    "type": "string",
                    "description": "会话标题（无 session_id 时可按标题查找）",
                },
                "last_turns": {
                    "type": "integer",
                    "description": "最近轮数（1-10，默认 2）",
                },
            },
        ),
        "rename": ActionSpec(
            required=("title",),
            properties={
                "title": {
                    "type": "string",
                    "description": "新会话标题（20 字以内）",
                },
                "target_title": {
                    "type": "string",
                    "description": "要改名的目标会话原标题；留空则改当前所在会话",
                },
            },
        ),
        "fork": ActionSpec(
            properties={
                "title": {
                    "type": "string",
                    "description": "新分支会话标题（20 字以内，可选）",
                },
                "target_title": {
                    "type": "string",
                    "description": "要分叉的目标会话标题；留空分叉当前会话最近已结束轮次",
                },
            },
        ),
        "working_context": ActionSpec(
            properties={
                "content": {
                    "type": "string",
                    "description": "工作上下文内容，留空则清除",
                }
            }
        ),
    },
)

SESSION_CTL_SPEC = ToolSpec(
    name="session_ctl",
    description=(
        "按标题查找、查看、重命名或分叉会话（标题≤20字，与会话 ID 绑定），"
        "或设置当前会话的工作上下文"
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "recent",
                    "find",
                    "inspect",
                    "rename",
                    "fork",
                    "working_context",
                ],
                "description": (
                    "recent 查列表，find 按名查找，inspect 看详情，"
                    "rename 重命名，fork 分叉会话，working_context 设上下文"
                ),
            },
            "session_id": {
                "type": "string",
                "description": "inspect 时的目标会话 ID",
            },
            "query": {"type": "string", "description": "find 时的标题关键字"},
            "title": {
                "type": "string",
                "description": "inspect 按标题查找，或 rename/fork 的新标题（≤20字）",
            },
            "target_title": {
                "type": "string",
                "description": "rename/fork 的目标会话原标题（留空用当前会话）",
            },
            "limit": {"type": "integer", "minimum": 1, "maximum": 20},
            "last_turns": {"type": "integer", "minimum": 1, "maximum": 10},
            "content": {"type": "string"},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.PARALLEL,
    effect=ToolEffect.READ_ONLY,
)


def _refine_session_spec(spec: ToolSpec, args: Mapping[str, Any]) -> ToolSpec:
    action = args.get("action")
    if action == "fork":
        return replace(
            spec,
            mode=ToolExecutionMode.EXCLUSIVE,
            effect=ToolEffect.NON_IDEMPOTENT,
        )
    if action in ("working_context", "rename"):
        return replace(
            spec,
            mode=ToolExecutionMode.EXCLUSIVE,
            effect=ToolEffect.IDEMPOTENT,
        )
    return spec


def register_session_tools(
    runtime: NikaToolRuntime,
    store: EventStore,
    ledger: NikaLedger,
    attachments: AttachmentStore | None = None,
) -> None:
    """Register 'session_ctl' onto runtime."""

    async def _handle_session_ctl(
        args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        action = str(args["action"])
        if action == "recent":
            return await _recent_sessions(
                store, ledger, ctx.session_id, int(args.get("limit", 5))
            )
        if action == "find":
            matches = await ledger.search_threads_by_title(
                str(args.get("query", "")), limit=int(args.get("limit", 10))
            )
            return Completed(_format_title_matches(matches))
        if action == "inspect":
            return await _inspect_session(
                store,
                ledger,
                str(args.get("session_id", "")),
                int(args.get("last_turns", 2)),
                title=str(args.get("title", "")),
            )
        if action == "rename":
            return await _rename_session(
                ledger,
                ctx.session_id,
                str(args.get("title", "")),
                target_title=str(args.get("target_title", "")),
            )
        if action == "fork":
            return await _fork_session(
                ledger,
                store,
                attachments,
                ctx.session_id,
                ctx.operation_id,
                title=str(args.get("title", "")),
                target_title=str(args.get("target_title", "")),
            )
        return _update_working_context(str(args.get("content", "")))

    runtime.register(
        SESSION_CTL_SPEC,
        _handle_session_ctl,
        refiner=_refine_session_spec,
        roles=["main"],
        actions=SESSION_CTL_ACTION_SCHEMA,
    )
