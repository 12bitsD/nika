"""Ledger records, SQLite row decoding, and approval-scope codecs."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .contracts import (
    ApprovalScope,
    OutputEvent,
    OutputEventKind,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    SpecialistId,
    TaskKind,
    TaskStatus,
    parse_specialist,
)

SCHEMA_VERSION = 5
APPROVAL_SCOPES = frozenset(ApprovalScope)

_APPROVAL_DENIAL_PATTERNS = (
    (
        re.compile(
            r"\[NEED_DECISION\] High-risk Feishu write blocked "
            r"\(command: .+\)\. Request user approval via "
            r"report_task\(status='need_decision'\) before retrying\.",
            re.DOTALL,
        ),
        ApprovalScope.LARK_HIGH_RISK,
    ),
    (
        re.compile(
            r"\[NEED_DECISION\] git_host_push to \S+ for '.+' requires "
            r"a server-side owner approval grant after need_decision "
            r"confirmation\.",
            re.DOTALL,
        ),
        ApprovalScope.GIT_HOST_PUSH,
    ),
    (
        re.compile(
            r"Unauthorized write outside '[^']+' in repo '[^']+': .+",
            re.DOTALL,
        ),
        ApprovalScope.WIKI_CURATE,
    ),
    (
        re.compile(
            r"Cannot overwrite '[^']+' page without explicit curate "
            r"authorization: .+",
            re.DOTALL,
        ),
        ApprovalScope.WIKI_CURATE,
    ),
)


class IngressAction(StrEnum):
    START_NEW = "start_new"
    DUPLICATE = "duplicate"
    STEER_ACTIVE = "steer_active"
    RESUME_DECISION = "resume_decision"
    HOLD_BLOCKED = "hold_blocked"


@dataclass(frozen=True)
class TaskRecord:
    """Immutable snapshot of one row in the tasks table."""

    task_id: str
    session_id: str
    parent_task_id: str | None
    origin_event_id: str | None
    origin_call_id: str | None
    thread_key: str
    kind: TaskKind
    specialist: SpecialistId | str
    depth: int
    status: TaskStatus
    report_status: ReportStatus | None
    prompt: str
    reply_target: ReplyTarget | None
    summary: str | None
    final_message_id: str | None
    created_at: str
    updated_at: str
    pending_approval_scope: str = ""
    live_card_id: str | None = None
    handoff_target: str = ""


@dataclass(frozen=True)
class ThreadRecord:
    """Immutable snapshot of one row in the threads table."""

    thread_key: str
    source: str
    workspace: str | None
    active_task_id: str | None
    last_session_id: str | None
    last_specialist: str | None
    last_task_id: str | None
    archived_at: str | None
    dreamed_at: str | None
    exported_at: str | None
    purged_at: str | None
    last_output_seq: int
    updated_at: str
    focus_specialist: str = "main"


@dataclass(frozen=True)
class ScheduleRecord:
    """Immutable snapshot of one row in the local schedules table."""

    schedule_id: str
    kind: str
    expr: str
    prompt: str
    target_source: str
    enabled: bool
    last_run_at: str | None
    next_run_at: str
    created_at: str


@dataclass(frozen=True)
class TraceHit:
    """One search hit from Nika's independent FTS5 trace index."""

    session_id: str
    thread_key: str
    source: str
    specialist: str
    occurred_at: str
    snippet: str


@dataclass(frozen=True)
class IngressDecision:
    """Ledger routing decision for an inbound event."""

    action: IngressAction
    task: TaskRecord | None


@dataclass(frozen=True)
class ChildTaskSpec:
    """Unified creation spec for ingress, dispatch, consult, and handoff tasks."""

    parent_task_id: str | None
    origin_event_id: str | None
    origin_call_id: str | None
    thread_key: str
    kind: TaskKind
    specialist: SpecialistId | str
    depth: int
    prompt: str
    reply_target: ReplyTarget | None = None


def _encode_target(target: ReplyTarget | None) -> str | None:
    if target is None:
        return None
    return json.dumps(
        {
            "kind": target.kind.value,
            "channel_id": target.channel_id,
            "callback_url": target.callback_url,
            "callback_token": target.callback_token,
            "notify_channel_id": target.notify_channel_id,
            "chat_id": target.chat_id,
            "root_message_id": target.root_message_id,
            "thread_id": target.thread_id,
            "card_id": target.card_id,
            "doc_token": target.doc_token,
            "comment_id": target.comment_id,
            "metadata": dict(target.metadata),
        },
        ensure_ascii=False,
    )


def _decode_target(raw: str | None) -> ReplyTarget | None:
    if not raw:
        return None
    data: dict[str, Any] = json.loads(raw)
    return ReplyTarget(
        kind=ReplyKind(data["kind"]),
        channel_id=str(data.get("channel_id", "")),
        callback_url=str(data.get("callback_url", "")),
        callback_token=str(data.get("callback_token", "")),
        notify_channel_id=str(data.get("notify_channel_id", "")),
        chat_id=str(data.get("chat_id", "")),
        root_message_id=str(data.get("root_message_id", "")),
        thread_id=str(data.get("thread_id", "")),
        card_id=str(data.get("card_id", "")),
        doc_token=str(data.get("doc_token", "")),
        comment_id=str(data.get("comment_id", "")),
        metadata=dict(data.get("metadata") or {}),
    )


def _validated_approval_scope(scope: str) -> str:
    normalized = scope.strip()
    if normalized and normalized not in APPROVAL_SCOPES:
        raise ValueError(f"Unsupported approval scope: {normalized}")
    return normalized


def _approval_scope_from_text(text: str) -> str:
    denial = text.strip()
    return next(
        (
            scope
            for pattern, scope in _APPROVAL_DENIAL_PATTERNS
            if pattern.fullmatch(denial)
        ),
        "",
    )


def _row_to_task(row: sqlite3.Row) -> TaskRecord:
    rep = row["report_status"]
    cols = row.keys()
    return TaskRecord(
        task_id=str(row["task_id"]),
        session_id=str(row["session_id"]),
        parent_task_id=row["parent_task_id"],
        origin_event_id=row["origin_event_id"],
        origin_call_id=row["origin_call_id"],
        thread_key=str(row["thread_key"]),
        kind=TaskKind(row["kind"]),
        specialist=parse_specialist(str(row["specialist"])),
        depth=int(row["depth"]),
        status=TaskStatus(row["status"]),
        report_status=ReportStatus(rep) if rep is not None else None,
        prompt=str(row["prompt"]),
        reply_target=_decode_target(row["reply_target_json"]),
        summary=row["summary"],
        final_message_id=row["final_message_id"],
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        pending_approval_scope=str(row["pending_approval_scope"] or ""),
        live_card_id=row["live_card_id"],
        handoff_target=(
            str(row["handoff_target"] or "")
            if "handoff_target" in cols
            else ""
        ),
    )


def _row_focus_specialist(row: sqlite3.Row, cols: list[str]) -> str:
    if "focus_specialist" in cols:
        return str(row["focus_specialist"])
    if row["last_specialist"]:
        return str(row["last_specialist"])
    return "main"


def _row_to_thread(row: sqlite3.Row) -> ThreadRecord:
    cols = row.keys()
    return ThreadRecord(
        thread_key=str(row["thread_key"]),
        source=str(row["source"]),
        workspace=row["workspace"],
        active_task_id=row["active_task_id"],
        last_session_id=row["last_session_id"],
        last_specialist=row["last_specialist"],
        last_task_id=row["last_task_id"],
        archived_at=row["archived_at"],
        dreamed_at=row["dreamed_at"],
        exported_at=row["exported_at"],
        purged_at=row["purged_at"],
        last_output_seq=int(row["last_output_seq"]),
        updated_at=str(row["updated_at"]),
        focus_specialist=_row_focus_specialist(row, cols),
    )


def _row_to_output(row: sqlite3.Row) -> OutputEvent:
    kind: OutputEventKind = row["kind"]
    return OutputEvent(
        seq=int(row["seq"]),
        thread_key=str(row["thread_key"]),
        task_id=str(row["task_id"]),
        session_id=str(row["session_id"]),
        specialist=str(row["specialist"]),
        kind=kind,
        payload=json.loads(str(row["payload_json"])),
        created_at=str(row["created_at"]),
    )


def _row_to_schedule(row: sqlite3.Row) -> ScheduleRecord:
    return ScheduleRecord(
        schedule_id=str(row["schedule_id"]),
        kind=str(row["kind"]),
        expr=str(row["expr"]),
        prompt=str(row["prompt"]),
        target_source=str(row["target_source"]),
        enabled=bool(row["enabled"]),
        last_run_at=row["last_run_at"],
        next_run_at=str(row["next_run_at"]),
        created_at=str(row["created_at"]),
    )
