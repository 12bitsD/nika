"""`/wish` ingress detection and plain-text chat context seeding.

Spec / Ownership:
- `/wish ...` routes to the hidden `wish` specialist, which runs on the
  standard AgentLoop with real tools, emits an amplified mission, and settles.
- Before a `wish` task's first turn, the card's latest non-`wish` session
  surface is rendered into one bounded plain-text seed turn via the public
  nextloop EventStore API (no raw SQL, no `bootstrap_messages`).
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from nextloop import (
    Completed,
    Event,
    EventStore,
    EventType,
    Message,
    NewEvent,
    SurfaceOp,
    ToolCall,
    ToolOutcome,
    ToolRuntime,
    ToolSpec,
    ValidatedCall,
    ValidationIssue,
)
from nextloop.events.codec import message_from_data, message_to_data

WISH_SPECIALIST = "wish"
WISH_MISSION_PREFIX = "wish_mission_"
_CONTEXT_BUDGET_CHARS = 8_000
_SUMMARY_BUDGET_CHARS = 2_000
_SNAPSHOT_HEADER = "[对话上下文快照 | 来自当前会话先前进展，仅供理解背景]\n"
_WISH_WRITE_TOOLS = frozenset(
    {"write", "edit", "wiki_propose_or_write", "lark_full", "git_host_push"}
)
_READONLY_ACTIONS = {"feishu_doc": "read", "wiki": "search"}

WISH_USAGE_TEXT = (
    "✨ **许愿模式（`/wish`）用法**\n"
    "- 代码审雷：`/wish 深度 review src/nika/memory/wiki.py src/nika/core/doc_lint.py`\n"
    "- 质量提速：`/wish 优化性能和代码质量 src/nika/memory/wiki_registry.py`\n"
    "- 文档润色：`/wish 把下面这篇文章写好一点\\n<原稿内容>`\n"
    "- 开放深挖：`/wish 设计一套高并发异步任务调度架构`"
)

_WISH_RE = re.compile(r"^\s*/wish(?:\s+([\s\S]*))?$", re.IGNORECASE)
_JSON_FENCE_RE = re.compile(r"```json\s*([\s\S]*?)```", re.IGNORECASE)
_NEGATION_RE = re.compile(
    r"别|不要|先不|只读|无需修改|不用改"
    r"|review|check|audit|看看|检查|评估|审视|复盘|排查",
    re.IGNORECASE,
)
_FIX_INTENT_RE = re.compile(
    r"修一下|修复一下|帮我修|帮我改|改掉|直接改|落地修"
    r"|修复(?!\s*(?:有没有|会不会|是否|方案|建议|记录|说明))"
    r"|重构(?!\s*(?:方案|建议|设计))"
    r"|fix (?:this|the|these|it)|apply (?:the )?fix",
    re.IGNORECASE,
)
_MSG_CTX_RE = re.compile(r"\[MessageContext\]\n[\s\S]*?\n\n")
_QUEUE_REMINDER_RE = re.compile(r"\[QueueReminder\]\n[\s\S]*?\n\n")
_SKILLS_BLOCK_RE = re.compile(
    r"^Available Skills:\n"
    r"(?:- [^\n]*(?:\n|$)(?:[ \t]+[^\n]*(?:\n|$))*)+",
    re.MULTILINE,
)
_RUNTIME_CTX_RE = re.compile(r"^\[RuntimeContext:[^\n]*\]\n?", re.MULTILINE)
_WORKING_CTX_RE = re.compile(r"^\[WorkingContext[^\n]*\]", re.MULTILINE)


def wish_mission_call_id(task_id: str) -> str:
    """Return the idempotent origin_call_id for a `wish` -> `main` handoff."""
    return f"{WISH_MISSION_PREFIX}{task_id}"


def is_wish_mission_call(call_id: str | None) -> bool:
    """Return True if call_id identifies a `wish` -> `main` handoff task."""
    return call_id is not None and call_id.startswith(WISH_MISSION_PREFIX)


def is_wish_prompt(raw: str) -> bool:
    """Return True if raw user input explicitly activates `/wish` Mode."""
    return bool(_WISH_RE.match(raw))


def extract_wish_body(raw: str) -> str:
    """Strip the leading `/wish` token and return trimmed wish text."""
    match = _WISH_RE.match(raw)
    return (match.group(1) or "").strip() if match else raw.strip()


def _last_mission_json(mission_text: str) -> Mapping[str, Any]:
    blocks = _JSON_FENCE_RE.findall(mission_text)
    if not blocks:
        return {}
    try:
        parsed = json.loads(blocks[-1])
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def wish_requests_fix(wish_prompt: str, mission_text: str = "") -> bool:
    """Only the user's `/wish` body grants write intent; footer may tighten."""
    body = extract_wish_body(wish_prompt)
    if not body or _NEGATION_RE.search(body) or not _FIX_INTENT_RE.search(body):
        return False
    footer = _last_mission_json(mission_text)
    ro = footer.get("read_only") is True
    no_fix = footer.get("fix_requested") is False
    return not (ro or no_fix)


def _is_write_call(name: str, arguments: Mapping[str, Any]) -> bool:
    if name in _WISH_WRITE_TOOLS:
        return True
    ro_action = _READONLY_ACTIONS.get(name)
    if ro_action is not None:
        return str(arguments.get("action") or ro_action) != ro_action
    return False


def _call_arguments(call: ToolCall) -> Mapping[str, Any]:
    try:
        parsed = json.loads(call.arguments or "{}")
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


class ReadOnlyToolView:
    """Hide and block write-capable tools for read-only `/wish` chains."""

    def __init__(self, inner: ToolRuntime) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def catalog(self) -> Sequence[ToolSpec]:
        specs: list[ToolSpec] = []
        for spec in self._inner.catalog():
            if spec.name in _WISH_WRITE_TOOLS:
                continue
            ro_action = _READONLY_ACTIONS.get(spec.name)
            if ro_action is not None:
                params = dict(spec.parameters)
                props = dict(params.get("properties") or {})
                action = dict(props.get("action") or {})
                if "enum" in action:
                    action["enum"] = [
                        a for a in action["enum"] if a == ro_action
                    ]
                    props["action"] = action
                    params["properties"] = props
                    spec = replace(spec, parameters=params)
            specs.append(spec)
        return specs

    def validate(
        self, calls: Sequence[ToolCall]
    ) -> tuple[tuple[ValidatedCall, ...], tuple[ValidationIssue, ...]]:
        allowed_calls = [
            c for c in calls if not _is_write_call(c.name, _call_arguments(c))
        ]
        valid, issues = self._inner.validate(allowed_calls)
        denied = tuple(
            ValidationIssue(
                call_id=c.call_id,
                name=c.name,
                message="Read-only /wish mode: write tools are disabled",
            )
            for c in calls
            if _is_write_call(c.name, _call_arguments(c))
        )
        return valid, (*issues, *denied)

    async def execute(
        self,
        call: ToolCall,
        arguments: Mapping[str, Any],
        *,
        session_id: str,
        turn: int,
        step: int,
        cancel: asyncio.Event,
    ) -> ToolOutcome:
        if _is_write_call(call.name, arguments):
            return Completed(
                "Read-only /wish mode: write tools are disabled",
                is_error=True,
            )
        return await self._inner.execute(
            call,
            arguments,
            session_id=session_id,
            turn=turn,
            step=step,
            cancel=cancel,
        )


def _clean_user_text(text: str) -> str:
    cleaned = _MSG_CTX_RE.sub("", text)
    cleaned = _QUEUE_REMINDER_RE.sub("", cleaned)
    cleaned = _RUNTIME_CTX_RE.sub("", cleaned)
    cleaned = _WORKING_CTX_RE.sub("", cleaned)
    cleaned = _SKILLS_BLOCK_RE.sub("", cleaned.strip())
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
    budget = max(0, max_chars - len(_SNAPSHOT_HEADER))
    head = ""
    if summary:
        head = f"[早前对话摘要]\n{summary[:_SUMMARY_BUDGET_CHARS]}"
        budget = max(0, budget - len(head) - 2)
    per_turn_cap = max(200, max_chars // 3)
    kept: list[str] = []
    used = 0
    for who, text in reversed(turns):
        line = f"{who}: {text}"
        if len(line) > per_turn_cap:
            line = line[:per_turn_cap]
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
    return _SNAPSHOT_HEADER + "\n\n".join(parts)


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
