"""Surface-event message projection and cross-entry 'session_ctl' tool.

Spec / Ownership:
- Single source of truth for projecting nextloop surface events into
  (turn, occurred_at, role, content) records (shared by session_ctl, export,
  and dreaming).
- Owns 'session_ctl' actions ('recent', 'inspect', 'working_context');
  action enum and integer bounds are enforced upstream by ToolSpec schema.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from nextloop import (
    Completed,
    Event,
    EventStore,
    EventType,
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

from .db import NikaLedger
from .tool_actions import ActionSchema, ActionSpec
from .tools import NikaToolRuntime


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
        if exclude_working_context and (
            ev.event_type
            not in (EventType.USER_MESSAGE, EventType.ASSISTANT_MESSAGE)
            or not content.strip()
            or content.startswith("[WorkingContext")
        ):
            continue
        out.append((ev.turn, ev.occurred_at, msg.role, content))
    return out


def _extract_turns(events: Sequence[Event]) -> list[tuple[str, str, str]]:
    """Group surface messages into ordered (timestamp, user, assistant) tuples."""
    user_texts: dict[int, str] = {}
    assistant_texts: dict[int, str] = {}
    timestamps: dict[int, str] = {}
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
            assistant_texts.get(t, ""),
        )
        for t in turns
    ]


async def _summarize_session(
    store: EventStore, ledger: NikaLedger, sid: str
) -> tuple[str, str] | None:
    turns = _extract_turns(await store.load_surface(sid))
    if not turns:
        return None
    updated_at = turns[-1][0]
    task = await ledger.get_task_by_session(sid)
    identity = task.thread_key if task is not None else sid
    line = (
        f"- session_id={sid} | entry={identity} | updated={updated_at}\n"
        f"  first_user: {turns[0][1][:120]}\n  last_reply: {turns[-1][2][:120]}"
    )
    return updated_at, line


async def _recent_sessions(
    store: EventStore,
    ledger: NikaLedger,
    current_session_id: str,
    limit: int,
) -> Completed:
    """List up to `limit` most recently updated non-current sessions."""
    sids = [
        sid for sid in await store.session_ids() if sid != current_session_id
    ]
    raw_items = [await _summarize_session(store, ledger, sid) for sid in sids]
    summaries = [item for item in raw_items if item is not None]
    summaries.sort(key=lambda item: item[0], reverse=True)
    chosen = [line for _, line in summaries[:limit]]
    if not chosen:
        return Completed("No other recent sessions found.")
    return Completed("\n".join(chosen))


async def _inspect_session(
    store: EventStore, session_id: str, last_turns: int
) -> Completed:
    """Return the last `last_turns` user/assistant exchanges of a session."""
    cleaned = session_id.strip()
    if not cleaned:
        raise ValueError("session_id is required for inspect")
    turns = _extract_turns(await store.load_surface(cleaned))
    if not turns:
        return Completed(f"Session '{cleaned}' has no recorded turns.")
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
        "inspect": ActionSpec(
            required=("session_id",),
            properties={
                "session_id": {"type": "string", "description": "目标会话 ID"},
                "last_turns": {
                    "type": "integer",
                    "description": "最近轮数（1-10，默认 2）",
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
    description="查询近期会话记录或设置当前会话的工作上下文",
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["recent", "inspect", "working_context"],
                "description": "recent 查列表，inspect 看详情，working_context 设上下文",
            },
            "session_id": {
                "type": "string",
                "description": "inspect 时的目标会话 ID",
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
    if args.get("action") == "working_context":
        return replace(
            spec,
            mode=ToolExecutionMode.EXCLUSIVE,
            effect=ToolEffect.IDEMPOTENT,
        )
    return spec


def register_session_tools(
    runtime: NikaToolRuntime, store: EventStore, ledger: NikaLedger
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
        if action == "inspect":
            return await _inspect_session(
                store,
                str(args.get("session_id", "")),
                int(args.get("last_turns", 2)),
            )
        return _update_working_context(str(args.get("content", "")))

    runtime.register(
        SESSION_CTL_SPEC,
        _handle_session_ctl,
        refiner=_refine_session_spec,
        roles=["main"],
        actions=SESSION_CTL_ACTION_SCHEMA,
    )
