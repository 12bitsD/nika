"""`/wish` ingress detection and plain-text chat context seeding.

Spec / Ownership:
- `/wish ...` routes to the hidden `wish` specialist, which runs on the
  standard AgentLoop with real tools, emits an amplified mission, and settles.
- Before a `wish` task's first turn, the card's latest non-`wish` session
  surface is rendered into one bounded plain-text seed turn via the public
  nextloop EventStore API (no raw SQL, no `bootstrap_messages`).
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from nextloop import (
    Event,
    EventStore,
    EventType,
    Message,
    NewEvent,
    SurfaceOp,
)
from nextloop.events.codec import message_from_data, message_to_data

WISH_SPECIALIST = "wish"
_CONTEXT_BUDGET_CHARS = 20_000
_SUMMARY_BUDGET_CHARS = 4_000

WISH_USAGE_TEXT = (
    "✨ **许愿模式（`/wish`）用法**\n"
    "- 代码审雷：`/wish 深度 review src/nika/wiki.py src/nika/doc_lint.py`\n"
    "- 质量提速：`/wish 优化性能和代码质量 src/nika/wiki_registry.py`\n"
    "- 文档润色：`/wish 把下面这篇文章写好一点\\n<原稿内容>`\n"
    "- 开放深挖：`/wish 设计一套高并发异步任务调度架构`"
)

_WISH_RE = re.compile(r"^\s*/wish(?:\s+([\s\S]*))?$", re.IGNORECASE)
_MSG_CTX_RE = re.compile(r"\[MessageContext\]\n[\s\S]*?(?:\n\n|\Z)")
_QUEUE_REMINDER_RE = re.compile(r"\[QueueReminder\]\n[\s\S]*?(?:\n\n|\Z)")
_RUNTIME_CTX_RE = re.compile(r"^\[RuntimeContext:[^\n]*\]\n?", re.MULTILINE)
_WORKING_CTX_RE = re.compile(r"^\[WorkingContext[^\n]*\]", re.MULTILINE)


def is_wish_prompt(raw: str) -> bool:
    """Return True if raw user input explicitly activates `/wish` Mode."""
    return bool(_WISH_RE.match(raw))


def extract_wish_body(raw: str) -> str:
    """Strip the leading `/wish` token and return trimmed wish text."""
    match = _WISH_RE.match(raw)
    return (match.group(1) or "").strip() if match else raw.strip()


def _clean_user_text(text: str) -> str:
    cleaned = _MSG_CTX_RE.sub("", text)
    cleaned = _QUEUE_REMINDER_RE.sub("", cleaned)
    cleaned = _RUNTIME_CTX_RE.sub("", cleaned)
    cleaned = _WORKING_CTX_RE.sub("", cleaned)
    return cleaned.strip()


def _surface_turns(
    events: Sequence[Event], start: int
) -> list[tuple[str, str]]:
    turns: list[tuple[str, str]] = []
    for ev in events[start:]:
        if ev.event_type not in (
            EventType.USER_MESSAGE,
            EventType.ASSISTANT_MESSAGE,
        ):
            continue
        raw_msg = ev.payload.get("message")
        if not isinstance(raw_msg, dict):
            continue
        try:
            msg = message_from_data(raw_msg)
        except (KeyError, TypeError, ValueError):
            continue
        if msg.tool_calls or not msg.content.strip():
            continue
        if ev.event_type == EventType.USER_MESSAGE:
            text = _clean_user_text(msg.content)
            if text:
                turns.append(("用户", text))
        else:
            turns.append(("助手", msg.content.strip()))
    return turns


def render_context_snapshot(
    events: Sequence[Event], *, max_chars: int = _CONTEXT_BUDGET_CHARS
) -> str:
    """Render a bounded plain-text transcript from surface events."""
    summary = ""
    start = 0
    for idx, ev in enumerate(events):
        if ev.event_type == EventType.COMPACTION:
            raw_summary = str(ev.payload.get("summary") or "").strip()
            if raw_summary:
                summary = raw_summary
                start = idx + 1
    turns = _surface_turns(events, start)
    if not summary and not turns:
        return ""
    head = ""
    budget = max_chars
    if summary:
        head = f"[早前对话摘要]\n{summary[:_SUMMARY_BUDGET_CHARS]}"
        budget = max(0, max_chars - len(head) - 2)
    kept: list[str] = []
    used = 0
    for who, text in reversed(turns):
        line = f"{who}: {text}"
        remaining = budget - used
        if remaining <= 0:
            break
        if len(line) > remaining:
            kept.append(line[:remaining])
            break
        kept.append(line)
        used += len(line) + 2
    kept.reverse()
    parts = [p for p in (head, "\n\n".join(kept)) if p]
    if not parts:
        return ""
    return (
        "[对话上下文快照 | 来自当前会话先前进展，仅供理解背景]\n"
        + "\n\n".join(parts)
    )


async def seed_wish_session(
    store: EventStore,
    *,
    source_session_id: str,
    wish_session_id: str,
    max_chars: int = _CONTEXT_BUDGET_CHARS,
) -> bool:
    """Append one closed plain-text seed turn into a fresh `wish` session."""
    if not source_session_id or source_session_id == wish_session_id:
        return False
    if await store.load_surface(wish_session_id):
        return False
    surface = await store.load_surface(source_session_id)
    snapshot = render_context_snapshot(surface, max_chars=max_chars)
    if not snapshot:
        return False
    epoch, last_seq, _ = await store.attach_writer(wish_session_id)
    ack = "已读取以上对话背景，将结合上下文解析本次 /wish 目标。"
    drafts = [
        NewEvent(EventType.TURN_START, turn=1, step=0),
        NewEvent(
            EventType.USER_MESSAGE,
            turn=1,
            step=1,
            surface_op=SurfaceOp.APPEND,
            payload={
                "message": message_to_data(
                    Message(role="user", content=snapshot)
                )
            },
        ),
        NewEvent(
            EventType.ASSISTANT_MESSAGE,
            turn=1,
            step=1,
            surface_op=SurfaceOp.APPEND,
            payload={
                "message": message_to_data(
                    Message(role="assistant", content=ack)
                )
            },
        ),
        NewEvent(
            EventType.TURN_END,
            turn=1,
            step=1,
            payload={"status": "succeeded", "reason": "wish_context_seed"},
        ),
    ]
    await store.append(wish_session_id, epoch, last_seq + 1, drafts)
    return True
