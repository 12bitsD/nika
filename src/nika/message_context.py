"""Sender-tagged turn envelope and queue awareness for specialist sessions."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from .contracts import SpecialistId, TaskKind
from .db import NikaLedger
from .ledger_records import TaskRecord, ThreadRecord, task_prompt_preview

USER_STEER_PREFIX = "[来自 牢大（本人插话，优先响应）]"
_QUEUE_PREVIEW_LIMIT = 3
_PREVIEW_CHARS = 42

_SOURCE_LABELS = {
    "feishu": "飞书话题",
    "feishu_thread": "飞书话题",
    "feishu_dm": "飞书私聊",
    "feishu_comment": "飞书评论",
    "web": "Web 会话",
    "cron": "定时任务",
    "pocket": "Pocket",
    "mcp": "MCP",
}

_QUEUE_REMINDER = (
    "[QueueReminder]\n"
    "你的消息按先来后到排队处理，你同一时间只办「当前这一条」：\n"
    "1. 看清谁在说话：标「分身协作」的是其他 Agent 找你干活，做完用 "
    "report_task 把结论和实证交回给它；标「牢大」的才是用户本人，用平时的"
    "人味口吻直接回。别把同事当牢大闲聊，也别把同事交代的事当成牢大的原话。\n"
    "2. 别串单、别抢跑：上面 queue 里排在后面的消息是独立请求（可能来自别的"
    "话题或别的分身），现在不要提前替它们动手，也不要把不同请求的背景、约束"
    "混在一起。做完手头这条，下一条自然会进来。\n"
    "3. 同一话题的连续留言共享当前会话上下文：如果对方是接着上一句追问或打回"
    "返工，基于已有进展增量继续即可，不用从零重来。"
)


class SenderKind(StrEnum):
    USER = "user"
    AGENT = "agent"
    HANDOFF = "handoff"
    CONSULT = "consult"
    PEER_REPLY = "peer_reply"


@dataclass(frozen=True)
class QueuedMessage:
    """One active or waiting message on a specialist's work queue."""

    position: int
    task: TaskRecord
    sender: str
    preview: str


def sender_kind(task: TaskRecord) -> SenderKind:
    if task.kind == TaskKind.CONSULT:
        return SenderKind.CONSULT
    if task.kind == TaskKind.DISPATCH:
        call_id = str(task.origin_call_id or "")
        if call_id.startswith("peer_reply_"):
            return SenderKind.PEER_REPLY
        if call_id == f"handoff_{task.parent_task_id}":
            return SenderKind.HANDOFF
        return SenderKind.AGENT
    return SenderKind.USER


def format_thread_ref(thread: ThreadRecord | None, thread_key: str) -> str:
    raw_source = (
        thread.source if thread is not None else thread_key.split(":", 1)[0]
    )
    source_label = _SOURCE_LABELS.get(raw_source, raw_source)
    title = (
        thread.custom_title
        if thread is not None and thread.custom_title
        else thread_key
    )
    return f"{source_label}「{title}」"


def describe_sender(
    task: TaskRecord,
    parent: TaskRecord | None,
    thread: ThreadRecord | None,
) -> str:
    ref = format_thread_ref(thread, task.thread_key)
    by = (
        str(parent.specialist)
        if parent is not None
        else SpecialistId.MAIN.value
    )
    kind = sender_kind(task)
    if kind == SenderKind.AGENT:
        return f"{by}（分身协作 · {ref}）"
    if kind == SenderKind.CONSULT:
        return f"{by}（只读盲审 · {ref}）"
    if kind == SenderKind.HANDOFF:
        return f"牢大（由 {by} 转交给你直接对话 · {ref}）"
    if kind == SenderKind.PEER_REPLY:
        return f"{by}（异步回包 · {ref}）"
    return f"牢大（本人直聊 · {ref}）"


def _reply_instruction(kind: SenderKind) -> str:
    if kind == SenderKind.AGENT:
        return (
            '做完这一条后调用 report_task(status="done"|"blocked"|"need_decision", '
            "summary=...) 把结果交回发起协作的分身。对方是同事不是牢大本人，"
            "summary 控制在 350 字以内，直接写根因、改动坐标、实测命令和退出码，"
            "别用跟牢大闲聊的口吻，也别对牢大喊话。"
        )
    if kind == SenderKind.CONSULT:
        return (
            "这是只读盲审，基于给定材料给出独立意见后调用 "
            'report_task(status="done", summary=...) 交回。'
        )
    if kind == SenderKind.HANDOFF:
        return (
            "现在是你直接跟牢大聊，直接输出正文回复；只有需要拍板、受阻或越界转交时"
            "才调 report_task。转交附言见下方正文。"
        )
    if kind == SenderKind.PEER_REPLY:
        return (
            "这是分身完成排队任务后的异步回包（不是牢大新发的消息）。"
            "请验收后直接以你的口吻向牢大交付/汇总，不要调用 report_task。"
        )
    return (
        '直接输出正文回复牢大，不要调用 report_task(status="done")；'
        "只有需要拍板（need_decision）、受阻（blocked）或越界转交（handoff）时"
        "才调 report_task。"
    )


async def load_specialist_queue(
    ledger: NikaLedger, specialist: str, *, limit: int = 6
) -> tuple[QueuedMessage, ...]:
    """Load the running + waiting queue with resolved senders and titles."""
    tasks = await ledger.list_specialist_queue(specialist, limit=limit)
    if not tasks:
        return ()
    parent_ids = [t.parent_task_id for t in tasks if t.parent_task_id]
    parents = await ledger.get_tasks_by_ids(parent_ids)
    thread_keys = list(dict.fromkeys(t.thread_key for t in tasks))
    threads = await ledger.get_threads_by_keys(thread_keys)
    items: list[QueuedMessage] = []
    for idx, item in enumerate(tasks, start=1):
        parent = parents.get(item.parent_task_id or "")
        thread = threads.get(item.thread_key)
        items.append(
            QueuedMessage(
                position=idx,
                task=item,
                sender=describe_sender(item, parent, thread),
                preview=task_prompt_preview(item, limit=_PREVIEW_CHARS).replace(
                    "\n", " "
                ),
            )
        )
    return tuple(items)


async def _waiting_queue(
    ledger: NikaLedger, task: TaskRecord, kind: SenderKind
) -> tuple[QueuedMessage, ...]:
    if (
        str(task.specialist) == SpecialistId.MAIN.value
        or kind == SenderKind.CONSULT
    ):
        return ()
    queue = await load_specialist_queue(
        ledger, str(task.specialist), limit=_QUEUE_PREVIEW_LIMIT + 2
    )
    return tuple(q for q in queue if q.task.task_id != task.task_id)


def _queue_lines(waiting: tuple[QueuedMessage, ...]) -> list[str]:
    if not waiting:
        return ["queue: 当前无排队，处理完这一条即可回复。"]
    lines = [
        f"queue: 正在处理第 1 条，后面还有 {len(waiting)} 条排队"
        "（按先来后到，一次只做一件）："
    ]
    for idx, item in enumerate(waiting[:_QUEUE_PREVIEW_LIMIT], start=2):
        lines.append(f"- #{idx} [等待中] {item.sender}：{item.preview}")
    extra = len(waiting) - _QUEUE_PREVIEW_LIMIT
    if extra > 0:
        lines.append(f"- … 另有 {extra} 条等待中")
    return lines


async def build_turn_envelope(
    ledger: NikaLedger, task: TaskRecord, thread: ThreadRecord | None
) -> str:
    """Render [MessageContext] and conditional [QueueReminder] for one turn."""
    parent = (
        await ledger.get_task(task.parent_task_id)
        if task.parent_task_id
        else None
    )
    sender = describe_sender(task, parent, thread)
    kind = sender_kind(task)
    waiting = await _waiting_queue(ledger, task, kind)
    lines = [
        "[MessageContext]",
        f"from: {sender}",
        f"reply_to: {_reply_instruction(kind)}",
        *_queue_lines(waiting),
    ]
    previous = await ledger.get_previous_session_task(
        task.session_id, exclude_task_id=task.task_id
    )
    switched = previous is not None and sender_kind(previous) != kind
    if (waiting or switched) and kind != SenderKind.CONSULT:
        lines.extend(["", _QUEUE_REMINDER])
    return "\n".join(lines)
