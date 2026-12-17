"""Classify the sender kind of a task record (pure, no storage imports)."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from nika.contracts import TaskKind
from nika.core.wish_mode import is_wish_mission_call


class SenderKind(StrEnum):
    USER = "user"
    AGENT = "agent"
    HANDOFF = "handoff"
    CONSULT = "consult"
    PEER_REPLY = "peer_reply"
    WISH = "wish"


def sender_kind(task: Any) -> SenderKind:
    if task.kind == TaskKind.CONSULT:
        return SenderKind.CONSULT
    if task.kind == TaskKind.DISPATCH:
        call_id = str(task.origin_call_id or "")
        if is_wish_mission_call(call_id):
            return SenderKind.WISH
        if call_id.startswith("peer_reply_"):
            return SenderKind.PEER_REPLY
        if call_id == f"handoff_{task.parent_task_id}":
            return SenderKind.HANDOFF
        return SenderKind.AGENT
    return SenderKind.USER
